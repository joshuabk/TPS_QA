"""Pair older plan exports with newer ones.

Three ways (any automatic pair can be hidden, and pairs can be made by hand):
  1. within one export run: plans of the same course that are the SAME TEST, meaning the same
     image and the same set of treatment fields (field Id and energy). The older calculation is
     the reference, the newest is checked against it.
  2. across export runs: the same patient, group (course) and plan Id exported at different times
     into the same folder (for a baseline export before the upgrade and a second export after it)

Each export folder is its own analysis: automatic pairs never join plans from two folders.
  3. by hand, on the "Pair by hand" page

The script's own calcOrder / counterpart members are NOT used for pairing: they name the two
most recently saved plans of a course, which in a course holding several different test plans
are usually two different tests. Plan names and UIDs are never assumed equal either: a
recalculated copy has a new name and UID.
"""
from datetime import timedelta

from ..models import Pair, PlanExport, RemovedPair

SAME_RUN_WINDOW = timedelta(minutes=30)   # exports of one script run lie within this time of each other


def _same_run(a, b):
    if a.exported is None or b.exported is None:
        return False
    return abs(a.exported - b.exported) <= SAME_RUN_WINDOW


def fingerprint(pe):
    """What makes two plan exports 'the same test': the image and the set of fields (Id and energy)."""
    fields = (pe.common_json or {}).get("fields") or []
    fset = frozenset(((f.get("field") or "").strip().lower(), (f.get("energy") or "").strip().lower())
                     for f in fields)
    if not pe.image_series_uid or not fset:
        return None
    return (pe.image_series_uid, fset)


def _age_key(pe):
    """Sorts older calculations first: calculation-log time, else the time in the export, else calcOrder."""
    t = pe.log_calculated or pe.calculated
    return (t is None, t, -(pe.calc_order or 0), pe.exported, pe.pk)


def _test_runs():
    """Plan exports sorted into lists that are the same test: same folder, patient, course, image and fields, one script run."""
    buckets = {}
    for pe in PlanExport.objects.exclude(exported=None).order_by("exported", "pk"):
        fp = fingerprint(pe)
        if fp is None:
            continue
        runs = buckets.setdefault((pe.folder, pe.patient_id, pe.group, fp), [])
        for run in runs:                       # exports of the same script run
            if _same_run(run[0], pe):
                run.append(pe)
                break
        else:
            runs.append([pe])
    return [run for runs in buckets.values() for run in runs]


def same_test_pairs():
    """(old, new) within one course and one export run: the newest calculation of a test against the one before it.
    Monte Carlo seed test plans (names ending in s1 / s2) are left out here: seed_pairs() handles them."""
    found = []
    for run in _test_runs():
        ordered = sorted((pe for pe in run if not pe.seed_role), key=_age_key)
        if len(ordered) >= 2:
            found.append((ordered[-2], ordered[-1]))
    return found


def seed_pairs():
    """Monte Carlo seed tests. Within one test (same course, image and fields):
      s1 against s2: two calculations from the same seed, which should be identical;
      the newest ordinary calculation against s1: the same plan from another seed, to see the statistical noise."""
    found = []
    for run in _test_runs():
        s1 = sorted((pe for pe in run if pe.seed_role == "s1"), key=_age_key)
        s2 = sorted((pe for pe in run if pe.seed_role == "s2"), key=_age_key)
        others = sorted((pe for pe in run if not pe.seed_role), key=_age_key)
        if s1 and s2:
            found.append((s1[-1], s2[-1]))
        seed = s1[-1] if s1 else (s2[-1] if s2 else None)
        if seed is not None and others:
            found.append((others[-1], seed))
    return found


def across_run_pairs():
    """(old, new) for the same patient, group and plan Id exported in two different script runs into the SAME folder."""
    found = []
    groups = {}
    for pe in PlanExport.objects.exclude(exported=None).order_by("exported"):
        groups.setdefault((pe.folder, pe.patient_id, pe.group, pe.plan), []).append(pe)
    for items in groups.values():
        for a, b in zip(items, items[1:]):
            if not _same_run(a, b) and not same_calculation(a, b):
                found.append((a, b))
    return found


def same_calculation(a, b):
    """True when two exports are the very same calculation of the very same plan, exported twice.

    Same plan UID and the same calculation time in the calculation logs: nothing was recalculated
    between the two exports, so comparing them proves nothing.
    """
    return bool(a.plan_uid and a.plan_uid == b.plan_uid
                and a.log_calculated and a.log_calculated == b.log_calculated)


def prune_mismatched_script_pairs():
    """Remove pairs made from the script's counterpart member that join two different tests."""
    removed = 0
    # each import folder is its own analysis: no automatic pair may join two folders
    for pair in Pair.objects.exclude(how_paired=Pair.HOW_MANUAL).select_related("old", "new"):
        if pair.old.folder != pair.new.folder:
            pair.delete()
            removed += 1
    # ordinary automatic pairs made before seed test plans were recognised
    wanted = {(a.pk, b.pk) for a, b in seed_pairs()}
    for pair in Pair.objects.filter(how_paired__in=[Pair.HOW_SAME_TEST, Pair.HOW_SEED]).select_related("old", "new"):
        if pair.seed_kind and (pair.old_id, pair.new_id) not in wanted:
            pair.delete()
            removed += 1
        elif pair.seed_kind and pair.how_paired != Pair.HOW_SEED:
            pair.how_paired = Pair.HOW_SEED
            pair.save(update_fields=["how_paired"])
    for pair in Pair.objects.filter(how_paired=Pair.HOW_COUNTERPART).select_related("old", "new"):
        if fingerprint(pair.old) != fingerprint(pair.new) or fingerprint(pair.old) is None:
            pair.delete()
            removed += 1
    # the same calculation exported twice (for example a second export with other settings)
    for pair in Pair.objects.filter(how_paired=Pair.HOW_ACROSS).select_related("old", "new"):
        if same_calculation(pair.old, pair.new):
            pair.delete()
            removed += 1
    # a pair found again in a later export run: keep the newest export of it
    seen = {}
    for pair in (Pair.objects.exclude(how_paired=Pair.HOW_MANUAL).select_related("old", "new")
                 .order_by("-new__exported", "-pk")):
        key = (pair.new.folder, pair.old.patient_id, pair.old.group, pair.old.plan_uid, pair.new.plan_uid)
        if key in seen and same_calculation(pair.old, seen[key].old) and same_calculation(pair.new, seen[key].new):
            pair.delete()
            removed += 1
        else:
            seen.setdefault(key, pair)
    return removed


def create_automatic_pairs():
    """Create the automatic pairs that do not exist yet. Returns the new Pair objects."""
    prune_mismatched_script_pairs()
    created = []
    removed = set(RemovedPair.objects.values_list("old_id", "new_id"))
    for how, pairs in ((Pair.HOW_SAME_TEST, same_test_pairs()), (Pair.HOW_SEED, seed_pairs()),
                       (Pair.HOW_ACROSS, across_run_pairs())):
        for old, new in pairs:
            if old.pk == new.pk:
                continue
            if (old.pk, new.pk) in removed or (new.pk, old.pk) in removed:     # deleted by the physicist
                continue
            if Pair.objects.filter(old=new, new=old).exists():     # already paired the other way round
                continue
            pair, made = Pair.objects.get_or_create(old=old, new=new, defaults={"how_paired": how})
            if made:
                created.append(pair)
    prune_mismatched_script_pairs()            # drops pairs repeated from an earlier export run
    alive = set(Pair.objects.filter(pk__in=[p.pk for p in created]).values_list("pk", flat=True))
    return [p for p in created if p.pk in alive]


def delete_pair(pair):
    """Delete a pair and its results. The two plans and their export files stay. The pair is remembered
    as removed so that 'Compare all again' or a new import does not bring it back."""
    RemovedPair.objects.get_or_create(old=pair.old, new=pair.new)
    pair.delete()


def create_manual_pair(old, new, note=""):
    RemovedPair.objects.filter(old=old, new=new).delete()
    RemovedPair.objects.filter(old=new, new=old).delete()
    pair, made = Pair.objects.get_or_create(old=old, new=new, defaults={"how_paired": Pair.HOW_MANUAL, "note": note})
    if not made and pair.hidden:
        pair.hidden = False
        pair.save(update_fields=["hidden"])
    return pair, made
