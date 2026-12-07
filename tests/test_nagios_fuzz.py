"""Nagios threshold parsing: every range form, units, macros, and seeded fuzzing.

Contract: the parser never crashes (only Unparseable/MacroThreshold, both ValueError), and the Opsview
normaliser never silently drops a check: unusable thresholds become a skipped, manual-review alert.
"""
import math
import random

import pytest

from dtmigrate import nagios
from dtmigrate.extract.opsview import MANUAL_PREFIX, normalise_check
from dtmigrate.rosetta import Rosetta
from dtmigrate.transform import Ownership, alerts

ROS, OWN = Rosetta(), Ownership(None)


def run(plugin, args, **extra):
    check = {"id": 1, "name": "t", "plugin": {"name": plugin}, "args": args, **extra}
    found = normalise_check(check, {})
    return found, [alerts.transform(a, ROS, OWN, "davis") for a in found]


# ---- every Nagios range form
@pytest.mark.parametrize("spec,value,cond", [
    ("10", 10.0, ""), ("0", 0.0, ""), ("10.5", 10.5, ""), ("-5", -5.0, ""), ("1e3", 1000.0, ""),
    ("10:", 10.0, "BELOW"), ("0:", 0.0, "BELOW"), ("~:10", 10.0, "ABOVE"), (":10", 10.0, "ABOVE"), ("0:10", 10.0, "ABOVE"),
    ("~:-5", -5.0, "ABOVE"), ("-5:", -5.0, "BELOW"),
    ("5:20", 20.0, "ABOVE"),                    # two-sided: upper bound, flagged
    ("@80:100", 80.0, "ABOVE"),                 # inside-range with natural maximum
    ("@0:20", 20.0, "BELOW"),                   # inside-range with natural minimum
    ("@10:20", 20.0, "ABOVE"),                  # inside-range, not expressible: flagged
    ("20%", 20.0, ""), ("15:%", None, None),
])
def test_range_forms(spec, value, cond):
    if value is None:
        with pytest.raises(nagios.Unparseable):
            nagios.parse_range(spec)
        return
    v, c, _ = nagios.parse_range(spec)
    assert (v, c) == (value, cond)


@pytest.mark.parametrize("spec", ["5:20", "@10:20", "@80:100", "@0:20", "5,4,3"])
def test_non_trivial_ranges_carry_a_note(spec):
    assert nagios.parse_range(spec)[2]


@pytest.mark.parametrize("spec", ["10", "10:", "~:10", "0:10", "20%"])
def test_simple_ranges_have_no_note(spec):
    assert nagios.parse_range(spec)[2] == []


def test_inverted_inside_range_never_becomes_plain_above_upper_bound():
    # @80:100 alerts when 80..100 (i.e. above 80); the old behaviour used 100, which would never fire
    assert nagios.parse_range("@80:100")[0] == 80.0


# ---- units
@pytest.mark.parametrize("text,value,kind", [
    ("20%", 20, "%"), ("5G", 5120, "size"), ("5GB", 5120, "size"), ("2048M", 2048, "size"), ("512k", 0.5, "size"),
    ("1T", 1048576, "size"), ("1500ms", 1.5, "time"), ("2s", 2, "time"), ("250us", 0.00025, "time"), ("7", 7, ""),
])
def test_units(text, value, kind):
    v, k = nagios.parse_number(text)
    assert math.isclose(v, value, rel_tol=1e-9) and k == kind


@pytest.mark.parametrize("text", ["5X", "five", "", "1.2.3", "inf", "nan", "5 6", "%", "--"])
def test_unparseable_numbers(text):
    with pytest.raises(nagios.Unparseable):
        nagios.parse_number(text)


# ---- macros
@pytest.mark.parametrize("text", ["%DISK_WARNING%", "$_HOSTX$", "~:%CPU_WARN%", "%A%,5,4"])
def test_macro_thresholds_are_flagged_not_parsed(text):
    with pytest.raises(nagios.MacroThreshold):
        nagios.parse_range(text)


def test_percent_is_not_mistaken_for_a_macro():
    assert nagios.parse_range("20%")[0] == 20.0


def test_macro_threshold_goes_to_manual_review():
    found, results = run("check_disk", "-w %DISK_WARNING% -c %DISK_CRITICAL% -p /srv")
    assert len(found) == 1 and not found[0].thresholds
    item = results[0][1]
    assert item["deployable"] is False and any("macro" in r for r in item["review"])


def test_host_address_macro_in_non_threshold_args_is_harmless():
    found, _ = run("check_cpu", "-H $HOSTADDRESS$ -w 80 -c 95")
    assert [t.value for t in found[0].thresholds] == [80, 95]


# ---- argument parsing
def test_repeated_flags_are_kept():
    assert nagios.parse_args_multi("-p / -p /var")["-p"] == ["/", "/var"]
    assert nagios.parse_args("-p / -p /var")["-p"] == "/var"


@pytest.mark.parametrize("args", ["-w 'unterminated", '-c "x', "'", '"', "-w", "--", "-", "=", "--warning=", "-w -c -p"])
def test_hostile_args_do_not_crash(args):
    nagios.parse_args(args)
    nagios.parse_args_multi(args)


def test_disk_two_partitions_make_two_alerts():
    found, _ = run("check_disk", "-w 10% -c 5% -p / -p /var")
    assert [a.query.metrics[0].labels["mountpoint"][1] for a in found] == ["/", "/var"]
    assert len({a.uid for a in found}) == 2 and len({a.name for a in found}) == 2


def test_disk_units_flag_scales_absolute_thresholds():
    found, _ = run("check_disk", "-w 100 -c 50 -u GB -p /archive")
    assert [t.value for t in found[0].thresholds] == [102400, 51200]


def test_disk_size_suffix_is_in_mb():
    found, _ = run("check_disk", "-w 5G -c 2G -p /backup")
    assert [t.value for t in found[0].thresholds] == [5120, 2048]


def test_disk_without_mount_point_is_flagged():
    _, [(_, item)] = run("check_disk", "-w 15% -c 7% -A")
    assert any("all filesystems" in r for r in item["review"])


def test_inode_only_disk_check_is_manual_not_dropped():
    found, [(_, item)] = run("check_disk", "-W 10% -K 5% -p /data")
    assert len(found) == 1 and item["deployable"] is False


def test_load_single_value_is_flagged():
    _, results = run("check_load", "-w 5 -c 10")
    assert len(results) == 1 and any("single load value" in r for r in results[0][1]["review"])


def test_load_partial_triplet_emits_only_given_periods():
    found, _ = run("check_load", "-w 5,4 -c 10,8")
    assert [a.query.metrics[0].labels["period"][1] for a in found] == ["1m", "5m"]


def test_event_handler_forces_manual():
    _, [(_, item)] = run("check_cpu", "-w 80 -c 95", event_handler="restart.sh")
    assert item["deployable"] is False and any(MANUAL_PREFIX in r for r in item["review"])


def test_nrpe_command_name_is_not_read_as_a_threshold():
    found, _ = run("check_nrpe", "-H $HOSTADDRESS$ -c CheckCounter -a x")
    assert found and not found[0].thresholds


# ---- ordering
@pytest.mark.parametrize("args,flagged", [
    ("-w 80 -c 95", False), ("-w 95 -c 80", True), ("-w 80 -c 80", False), ("-w 80: -c ~:95", True),
    ("-w ~:80 -c ~:95", False), ("-w ~:95 -c ~:80", True),
])
def test_warning_critical_ordering_is_flagged(args, flagged):
    _, [(_, item)] = run("check_cpu", args)
    assert any("more severe" in r or "opposite" in r for r in item["review"]) is flagged


def test_free_percent_ordering_for_below_direction():
    _, [(_, ok)] = run("check_disk", "-w 20% -c 10% -p /")
    _, [(_, bad)] = run("check_disk", "-w 10% -c 20% -p /")
    assert not any("more severe" in r for r in ok["review"])
    assert any("more severe" in r for r in bad["review"])


# ---- seeded property / fuzz tests
RNG_SEED = 20260211
ATOMS = ["", "0", "5", "10", "99.5", "100", "-3", "1e2", "~", ":", "@", ",", "%", "G", "MB", "ms", "s", "x", "$", "%M%", "$_H$",
         " ", "inf", "nan", "--", "1.2.3", "ü", "\t"]


def junk(rng):
    return "".join(rng.choice(ATOMS) for _ in range(rng.randint(0, 7)))


def test_fuzz_parse_range_never_crashes():
    rng = random.Random(RNG_SEED)
    for _ in range(4000):
        s = junk(rng)
        try:
            r = nagios.parse_range_ex(s)
        except nagios.Unparseable:
            continue
        assert math.isfinite(r.value) and r.condition in ("", "ABOVE", "BELOW")


def test_fuzz_parse_number_only_raises_unparseable():
    rng = random.Random(RNG_SEED + 1)
    for _ in range(4000):
        try:
            v, k = nagios.parse_number(junk(rng))
            assert math.isfinite(v) and k in ("", "%", "size", "time")
        except nagios.Unparseable:
            pass


def test_fuzz_parse_args_never_crashes():
    rng = random.Random(RNG_SEED + 2)
    flags = ["-w", "-c", "-p", "-H", "-u", "--warning=", "--critical=", "'", '"', "-", "--", "-r", "-C"]
    for _ in range(3000):
        text = " ".join(rng.choice(flags + ATOMS) for _ in range(rng.randint(0, 9)))
        out = nagios.parse_args(text)
        assert all(isinstance(k, str) and isinstance(v, str) for k, v in out.items())


PLUGINS = ["check_load", "check_disk", "check_mem", "check_cpu", "check_swap", "check_http", "check_nt", "check_nrpe",
           "check_procs", "check_ping", "check_unknown_script"]


def test_fuzz_normalise_never_crashes_and_never_drops():
    rng = random.Random(RNG_SEED + 3)
    for i in range(1500):
        plugin = rng.choice(PLUGINS)
        args = " ".join(rng.choice(["-w", "-c", "-p", "-H", "-v", "-l", "-u", "-r"]) + " " + junk(rng)
                        for _ in range(rng.randint(0, 5)))
        found = normalise_check({"id": i, "name": f"f{i}", "plugin": {"name": plugin}, "args": args}, {})
        assert found, f"dropped: {plugin} {args!r}"
        for a in found:
            alerts.transform(a, ROS, OWN, "davis")      # the full transform must not crash either


def test_fuzz_unparseable_threshold_is_manual_not_silent():
    rng = random.Random(RNG_SEED + 4)
    for i in range(300):
        bad = rng.choice(["fifty", "%MACRO%", "5X", "$_H$", "1.2.3", "ten%"])
        found, [(_, item)] = run("check_cpu", f"-w {bad} -c 95")
        assert not found[0].thresholds
        assert item["deployable"] is False and any(MANUAL_PREFIX in r for r in item["review"])


def test_fuzz_valid_pairs_respect_or_flag_ordering():
    rng = random.Random(RNG_SEED + 5)
    for _ in range(400):
        w, c = rng.randint(0, 200), rng.randint(0, 200)
        _, [(_, item)] = run("check_cpu", f"-w {w} -c {c}")
        flagged = any("more severe" in r for r in item["review"])
        assert flagged == (w > c), (w, c, item["review"])
        assert item["deployable"] is True


def test_fuzz_valid_numeric_thresholds_round_trip():
    rng = random.Random(RNG_SEED + 6)
    for _ in range(300):
        w, c = round(rng.uniform(0, 100), 2), round(rng.uniform(0, 100), 2)
        found, _ = run("check_cpu", f"-w {w} -c {c}")
        assert [t.value for t in found[0].thresholds] == [w, c]
