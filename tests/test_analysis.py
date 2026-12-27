"""Generated curves with known answers. Time is Unix seconds from T0, and nothing here reads a clock."""

from __future__ import annotations

import ast
import math
import random
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fireboard_mcp import analysis
from fireboard_mcp.analysis import compare, downsample, eta, problems, rate, stability, stalled

T0 = 1_780_000_000.0
MIN = 60.0
HOUR = 3600.0


def curve(f, minutes, start=0, every=1.0):
    """f(minutes since T0), sampled from start to minutes, both included."""
    n = int((minutes - start) / every)
    return [(T0 + (start + i * every) * MIN, float(f(start + i * every))) for i in range(n + 1)]


def flat(value, minutes, **kw):
    return curve(lambda m: value, minutes, **kw)


def at(minutes):
    return T0 + minutes * MIN


def noisy(points, rng, size):
    return [(t, v + rng.uniform(-size, size)) for t, v in points]


def approach(start, pit, k_per_hour):
    return lambda m: pit - (pit - start) * math.exp(-k_per_hour * m / 60)


def approach_time(value, target, pit, k_per_hour):
    """Minutes from value to target."""
    return 60 * math.log((pit - value) / (pit - target)) / k_per_hour


def codes(found):
    return [p.code for p in found]


# --- FireBoard's chart of a long cook ---------------------------------------------------------------------------
def thinned(f, minutes, seconds):
    """What a chart holds when FireBoard has thinned it: seen up to 305 seconds apart, with a point missing at times."""
    points = curve(f, minutes, every=seconds / 60)
    return [p for i, p in enumerate(points) if (len(points) - i) % 40 != 20] + [(at(minutes), float(f(minutes)))]


@pytest.mark.parametrize("seconds", [60, 120, 185, 245, 305])
def test_a_thinned_chart_still_gives_a_rate_a_finish_and_the_pit(seconds):
    food, pit = thinned(lambda m: 60 + m / 12, 1380, seconds), thinned(lambda m: 250, 1380, seconds)
    now = at(1380)
    assert rate(food, now).f_per_hour == pytest.approx(5, abs=0.01)
    found = eta(food, 190, pit, now)
    assert found.reason is None and found.earliest.timestamp() < now + 3 * HOUR < found.latest.timestamp()
    assert stability(pit, 250, now).state == "holding"


@pytest.mark.parametrize("wild", [32.0, 500.0])
def test_one_wild_reading_does_not_move_a_thinned_rate(wild):
    points = thinned(lambda m: 60 + m / 12, 1380, 305)
    points[-3] = (points[-3][0], wild)
    assert rate(points, at(1380)).f_per_hour == pytest.approx(5, abs=0.5)


def test_a_stall_shows_in_a_thinned_chart():
    food, pit = thinned(lambda m: 160, 1380, 305), thinned(lambda m: 250, 1380, 305)
    assert stalled(food, pit, at(1380)) and eta(food, 203, pit, at(1380)).reason == "stalled"


def test_a_real_silence_splits_a_thinned_chart_and_a_dense_one():
    thin, dense = thinned(lambda m: 100, 600, 305), flat(100, 600)
    for points, silent in ((thin, 13), (dense, 6)):
        later = [(t + 600 * MIN + silent * MIN, v + 50) for t, v in points]
        assert rate(points + later, at(600 + silent + 5)) is None
        assert compare(points + later, T0, points, T0, (600 + silent / 2) * MIN) is None


def test_two_thinned_cooks_compare_at_any_moment():
    one, other = (thinned(lambda m, r=r: 60 + m / r, 1380, 305) for r in (12, 10))
    for minutes in range(10, 1380, 7):
        found = compare(one, T0, other, T0, minutes * MIN)
        assert found is not None and found.earlier_f == pytest.approx(60 + minutes / 10)


# --- rate ---------------------------------------------------------------------------------------
def test_rate_of_a_steady_rise():
    found = rate(curve(lambda m: 100 + m / 5, 60), at(60))
    assert found.f_per_hour == pytest.approx(12)
    assert (found.points, found.span_s) == (31, 30 * MIN)


@pytest.mark.parametrize("wild", [-40.0, 32.0, 900.0])
@pytest.mark.parametrize("where", [0, 15, -1])
def test_one_wild_reading_does_not_move_the_rate(wild, where):
    points = curve(lambda m: 100 + m / 5, 30)
    points[where] = (points[where][0], wild)
    assert rate(points, at(30)).f_per_hour == pytest.approx(12, abs=0.01)


def test_rate_with_noise():
    points = noisy(curve(lambda m: 100 + m / 5, 60), random.Random(1), 1.0)
    assert rate(points, at(60)).f_per_hour == pytest.approx(12, abs=2)


@pytest.mark.parametrize(
    ("minutes", "every", "enough"),
    [
        (9, 1, False),  # under 10 minutes
        (10, 1, True),
        (12, 2, False),  # 7 readings
        (14, 2, True),  # 8 readings
    ],
)
def test_rate_needs_ten_minutes_and_eight_points(minutes, every, enough):
    assert (rate(curve(lambda m: 100 + m, minutes, every=every), at(minutes)) is not None) is enough


def test_rate_does_not_reach_across_a_gap():
    before = flat(100, 30)
    after = curve(lambda m: 150 + (m - 36) / 5, 48, start=36)  # 6 minutes later, and 50 F higher
    assert rate(before + after, at(44)) is None
    assert rate(before + after, at(48)).f_per_hour == pytest.approx(12)


def test_a_gap_of_exactly_five_minutes_does_not_split():
    points = [(at(5 * i), 100.0 + i) for i in range(20)]
    assert rate(points, at(95), window_s=HOUR).f_per_hour == pytest.approx(12)


def test_rate_is_none_when_the_data_stopped():
    points = curve(lambda m: 100 + m, 30)
    assert rate(points, at(35)) is not None
    assert rate(points, at(35.1)) is None


def test_rate_takes_shuffled_repeated_and_broken_readings_and_none_after_now():
    points = curve(lambda m: 100 + m / 5, 90)
    points += [(at(20.5), math.nan), (math.inf, 100.0), points[3]]
    random.Random(2).shuffle(points)
    assert rate(points, at(60)).f_per_hour == pytest.approx(12)


def test_rate_of_nothing():
    assert rate([], T0) is None


def test_the_slope_work_is_bounded(monkeypatch):
    seen = []
    real = analysis._thin
    monkeypatch.setattr(analysis, "_thin", lambda run: seen.append((len(run), len(out := real(run)))) or out)
    points = curve(lambda m: 100 + m / 5, 60, every=1 / 12)  # a reading every 5 seconds
    assert rate(points, at(60), window_s=HOUR).f_per_hour == pytest.approx(12)
    assert seen == [(721, analysis.MAX_SLOPE_POINTS)]


# --- stall --------------------------------------------------------------------------------------
def test_a_stall_needs_forty_minutes():
    points = curve(lambda m: 100 + m if m < 60 else 160 + (m - 60) / 60, 200)
    pit = flat(250, 200)
    assert not stalled(points, pit, at(60))
    assert stalled(points, pit, at(100))
    assert stalled(points, pit, at(200))


@pytest.mark.parametrize(
    ("food", "per_hour", "pit", "expected"),
    [
        (160, 1, 250, True),
        (160, 3.9, 250, True),
        (160, 4.1, 250, False),
        (160, -2, 250, True),  # evaporation can cool it a little
        (160, -10, 250, False),  # that is falling, not stalled
        (135, 1, 250, False),
        (141, 1, 250, True),
        (184, 0.5, 250, True),
        (187, 1, 250, False),
        (160, 1, 185, False),  # the pit is close, so slow is what it should be
        (160, 1, 195, True),
    ],
)
def test_what_counts_as_a_stall(food, per_hour, pit, expected):
    points = curve(lambda m: food + per_hour * (m - 60) / 60, 60)
    assert stalled(points, flat(pit, 60), at(60)) is expected


def test_no_stall_is_claimed_without_a_pit_or_forty_unbroken_minutes():
    points = flat(160, 120)
    assert not stalled(points, [], at(120))
    assert not stalled([p for p in points if not at(80) < p[0] < at(90)], flat(250, 120), at(120))


# --- ETA ----------------------------------------------------------------------------------------
def when(moment):
    return (moment.timestamp() - T0) / MIN


def test_eta_of_a_steady_rise_holds_the_answer():
    points = curve(lambda m: 100 + m / 3, 60)  # 120 F now, 20 F an hour, 40 F to go
    found = eta(points, 160, flat(300, 60), at(60))
    assert found.reason is None
    assert found.earliest.tzinfo is UTC
    # The line says 2 hours, and the approach to the pit a little more. 15% on each end.
    assert when(found.earliest) == pytest.approx(60 + 120 * 0.85, abs=2)
    assert 60 + 120 * 1.15 < when(found.latest) < 60 + 120 * 1.6


@pytest.mark.parametrize("seed", range(20))
def test_eta_of_an_approach_to_the_pit_holds_the_answer(seed):
    rng = random.Random(seed)
    pit, k = rng.uniform(225, 325), rng.uniform(0.15, 0.6)
    target = rng.uniform(145, 175)
    now_f = target - rng.uniform(5, 50)
    start = pit - (pit - now_f) * math.exp(k * 75 / 60)  # so that it is at now_f at minute 75
    points = noisy(curve(approach(start, pit, k), 75), rng, 0.3)
    found = eta(points, target, noisy(flat(pit, 75), rng, 5), at(75))
    answer = 75 + approach_time(now_f, target, pit, k)
    assert when(found.earliest) < answer < when(found.latest)


def test_eta_is_at_least_ten_minutes_wide_and_never_in_the_past():
    points = curve(lambda m: 100 + m, 59)  # 159 F, and a minute from done
    found = eta(points, 160, [], at(59))
    assert (found.latest - found.earliest).total_seconds() == pytest.approx(600)
    assert when(found.earliest) >= 59


def test_eta_has_no_upper_end_with_the_stall_ahead():
    points, pit = curve(lambda m: 80 + m / 2, 60), flat(250, 60)
    ahead = eta(points, 203, pit, at(60))
    assert (ahead.latest, ahead.reason) == (None, None)
    assert when(ahead.earliest) > 60
    assert "stall" in ahead.basis and "hours" in ahead.basis
    assert eta(points, 175, pit, at(60)).latest is not None  # chicken has no stall ahead
    past = curve(lambda m: 121 + m / 2, 60)  # 151 F
    assert eta(past, 203, pit, at(60)).latest is not None


def test_eta_without_a_pit_says_so():
    found = eta(curve(lambda m: 100 + m / 3, 60), 160, [], at(60))
    assert found.latest is not None
    assert "pit temperature is not known" in found.basis


RISING = curve(lambda m: 100 + m / 3, 60)


@pytest.mark.parametrize(
    ("points", "target", "pit", "now", "reason"),
    [
        (RISING, None, 250, 60, "no_target"),
        (RISING, math.nan, 250, 60, "no_target"),
        (RISING, 120, 250, 60, "reached"),
        (RISING, 110, 250, 60, "reached"),
        ([], 160, 250, 60, "not_enough_history"),
        (RISING[:6], 160, 250, 5, "not_enough_history"),
        (flat(160, 60), 203, 250, 60, "stalled"),
        (curve(lambda m: 130 - m / 3, 60), 160, 250, 60, "falling"),
        (RISING, 160, 150, 60, "pit_below_target"),
        (RISING, 160, 160, 60, "pit_below_target"),
        (RISING, 160, 250, 62.1, "stale"),
        (RISING, 110, 250, 62.1, "stale"),  # it was done, and an old reading is not the current one
        (flat(100, 60), 160, 250, 60, "too_far"),
        (curve(lambda m: 100 + m / 60, 60), 160, 250, 60, "too_far"),
        (curve(lambda m: 100 + m / 60, 60), 203, 250, 60, "too_far"),
        # it fell for most of the hour, and has risen for 21 minutes
        (curve(lambda m: 130 - m if m < 39 else 91 + (m - 39) / 2, 60), 160, 250, 60, "not_enough_history"),
    ],
)
def test_eta_is_null_with_a_reason(points, target, pit, now, reason):
    found = eta(points, target, flat(pit, now), at(now))
    assert (found.earliest, found.latest, found.reason) == (None, None, reason)
    assert found.basis.endswith(".")


@pytest.mark.parametrize("wild", [32.0, 500.0])
def test_one_wild_last_reading_changes_no_answer(wild):
    before = eta(RISING, 160, flat(250, 61), at(61))
    after = eta([*RISING, (at(61), wild)], 160, flat(250, 61), at(61))
    assert after.reason is None
    assert when(after.earliest) == pytest.approx(when(before.earliest), abs=5)
    assert when(after.latest) == pytest.approx(when(before.latest), abs=5)


def test_a_wild_first_reading_after_a_gap_is_not_a_finish():
    assert eta([*RISING, (at(70), 400.0)], 160, flat(250, 70), at(70)).reason == "not_enough_history"


def test_a_gap_does_not_hide_a_stall():
    """After a gap there are not 40 minutes yet, so stalled() cannot say, and the ETA still must not."""
    points = [p for p in curve(lambda m: 158 + m / 60, 120) if not at(90) < p[0] < at(100)]
    pit = flat(250, 120)
    for minute in range(110, 121):
        assert not stalled(points, pit, at(minute))
        assert eta(points, 203, pit, at(minute)).reason == "stalled"


def test_the_eta_never_contradicts_the_stall_flag():
    """The pit cooled 15 minutes ago: over 40 minutes it was hot enough for a stall, over 20 it was not."""
    points, pit = curve(lambda m: 160 + m / 60, 60), curve(lambda m: 250 if m < 45 else 186, 60)
    assert stalled(points, pit, at(60))
    assert eta(points, 165, pit, at(60)).reason == "stalled"


def test_an_open_lid_does_not_put_the_pit_below_the_target():
    pit = curve(lambda m: 120 if m > 54 else 250, 60)
    assert eta(RISING, 160, pit, at(60)).reason is None


def stall_and_recovery(m):
    """Up 40 F an hour to 160 F at minute 150, 0.5 F an hour for 3 hours, then 15 F an hour."""
    if m < 150:
        return 60 + m * 40 / 60
    if m < 330:
        return 160 + (m - 150) / 120
    return 161.5 + (m - 330) / 4


def test_a_cook_with_a_stall_and_a_recovery():
    done = 330 + (203 - 161.5) * 4
    points = noisy(curve(stall_and_recovery, 520), random.Random(3), 0.3)
    pit = noisy(flat(250, 520), random.Random(4), 8)
    answers = {m: eta(points, 203, pit, at(m)) for m in range(15, int(done) - 5)}
    # Before 150 F there is a stall ahead, and no upper end.
    assert all(a.latest is None for m, a in answers.items() if m < 134)
    # From 20 minutes in to the end of the stall there is no ETA at all.
    assert {a.reason for m, a in answers.items() if 170 <= m <= 330} == {"stalled"}
    assert stalled(points, pit, at(200)) and not stalled(points, pit, at(400))
    # An hour after it ends the range holds the answer, all the way.
    for m, answer in answers.items():
        if m >= 390:
            assert when(answer.earliest) < done < when(answer.latest), m


@pytest.mark.parametrize("seed", range(60))
def test_no_eta_during_any_stall(seed):
    """A property over random stalls: their level, slope, noise, sampling, wild readings, gaps, and pit."""
    rng = random.Random(seed)
    level, slope = rng.uniform(146, 178), rng.uniform(-1.5, 1.5)
    every, start = rng.choice([0.25, 0.5, 1, 2]), 60
    climb = rng.uniform(15, 60)
    points = noisy(
        curve(lambda m: level + (climb if m < start else slope) * (m - start) / 60, 240, every=every), rng, 0.3
    )
    for _ in range(3):
        i = rng.randrange(len(points))
        points[i] = (points[i][0], rng.choice([32.0, 400.0]))
    gap = rng.uniform(110, 200)
    points = [p for p in points if not at(gap) < p[0] < at(gap + 8)]
    pit = noisy(flat(rng.uniform(225, 300), 240, every=every), rng, 8) if rng.random() < 0.8 else []
    target = rng.uniform(195, 205)
    for minute in range(start + 40, 241, 3):
        found = eta(points, target, pit, at(minute))
        assert (found.earliest, found.latest) == (None, None), (minute, found)
        assert found.reason in {"stalled", "not_enough_history", "stale"}, (minute, found)


@pytest.mark.parametrize("seed", range(60))
def test_eta_keeps_its_promises_on_random_series(seed):
    """Never raises, has a range or a reason, and gives no time when the stall flag is up."""
    rng = random.Random(1000 + seed)
    value, points = rng.uniform(40, 200), []
    drift, t = rng.uniform(-10, 40), T0
    for _ in range(rng.randrange(0, 200)):
        t += rng.choice([5, 60, 60, 60, 120, 400])
        value += drift * 60 / 3600 + rng.gauss(0, 1)
        points.append((t, value))
        if rng.random() < 0.02:
            drift = rng.uniform(-10, 40)
    pit = [(when_, rng.gauss(rng.choice([225, 160]), 10)) for when_, _ in points]
    for now in (t, t + 100, t + 400):
        target = rng.uniform(130, 210)
        found = eta(points, target, pit, now)
        assert (found.reason is None) == (found.earliest is not None)
        if found.latest is not None:
            assert found.latest.timestamp() - found.earliest.timestamp() >= 600 - 1e-3
            assert found.latest.timestamp() - now <= 24 * HOUR
        if found.earliest is not None:
            assert found.earliest >= datetime.fromtimestamp(now, UTC)
        if stalled(points, pit, now):
            assert found.earliest is None


# --- pit stability ------------------------------------------------------------------------------
def test_a_holding_pit():
    found = stability(curve(lambda m: 225 + 5 * math.sin(m / 4), 120), 225, at(120))
    assert found.state == "holding"
    assert found.mean_f == pytest.approx(225, abs=1)
    assert 5 < found.spread_f <= 10
    assert found.share_within == 1


@pytest.mark.parametrize(
    ("f", "minutes", "state"),
    [
        (lambda m: 70 + 2 * m, 60, "warming_up"),
        (lambda m: min(70 + 2 * m, 225), 80, "warming_up"),  # in the band for 10 minutes
        (lambda m: min(70 + 2 * m, 225), 100, "holding"),  # and for 30
        (lambda m: 225 if m < 60 else 180 + (m - 60), 80, "recovering"),
        (lambda m: 225 if m < 60 else 225 - (m - 60), 90, "falling"),
        (lambda m: 70 + 2 * m if m < 50 else 170 - (m - 50) / 2, 90, "falling"),  # it never got there
        (lambda m: 225 if m < 60 else 200, 90, "drifting"),
        (lambda m: 225 if m < 60 else 250, 90, "drifting"),
        (lambda m: 300 - m / 2, 60, "recovering"),  # above, and coming down
        (lambda m: 225 if m < 60 else 225 + 3 * (m - 60), 80, "runaway"),
        (lambda m: 225 if m < 60 else 225 + 3 * (m - 60), 72, "drifting"),  # not 40 F over yet
    ],
)
def test_pit_states(f, minutes, state):
    assert stability(curve(f, minutes), 225, at(minutes)).state == state


def test_the_share_is_of_time_and_not_of_readings():
    points = flat(225, 30, every=2) + flat(180, 60, start=30.1, every=0.1)
    assert stability(points, 225, at(60)).share_within == pytest.approx(0.5, abs=0.03)


def test_lid_pauses_are_left_out():
    pit = curve(lambda m: 150 if 40 <= m <= 48 else 225, 70)
    with_pause = stability(pit, 225, at(70), [(at(40), at(48))])
    assert (with_pause.state, with_pause.mean_f, with_pause.share_within) == ("holding", 225, 1)
    assert stability(pit, 225, at(70)).share_within < 0.9


def test_a_pit_just_after_a_lid_pause_is_recovering():
    pit = curve(lambda m: 225 if m < 60 else 180 + (m - 60), 72)
    assert stability(pit, 225, at(72), [(at(60), at(67))]).state == "recovering"


def test_one_wild_pit_reading_changes_nothing():
    for i in (10, 60):
        pit = flat(225, 60)
        pit[i] = (pit[i][0], 900.0)
        assert stability(pit, 225, at(60)) == analysis.Stability("holding", 225, 0, 1)


def test_unknown_stability():
    nothing = analysis.Stability("unknown", None, None, None)
    assert stability([], 225, at(0)) == nothing
    assert stability(flat(225, 9), 225, at(9)) == nothing
    assert stability(flat(225, 60), 225, at(62.1)) == nothing
    no_setpoint = stability(flat(225, 60), None, at(60))
    assert (no_setpoint.state, no_setpoint.mean_f, no_setpoint.share_within) == ("unknown", 225, None)


# --- problems -----------------------------------------------------------------------------------
def test_a_healthy_device_has_no_problems():
    found = problems(
        at(60),
        last_reading_at=at(60),
        pit=flat(225, 60),
        setpoint_f=225,
        drive_active=True,
        fan=flat(20, 60),
        fan_max_percent=30,
        battery_percent=20,
    )
    assert found == ()


@pytest.mark.parametrize(
    ("f", "expected"),
    [
        (lambda m: 225 + 5 * m, True),
        (lambda m: 280, False),  # over, and not rising
        (lambda m: 200 + m, False),  # rising, and not 40 F over
        (lambda m: 300 - m, False),
        (lambda m: 280 if m < 25 else 280 + 5 * (m - 25), False),  # rising for 5 minutes
    ],
)
def test_pit_runaway(f, expected):
    found = problems(at(30), last_reading_at=at(30), pit=curve(f, 30), setpoint_f=225)
    assert ("pit_runaway" in codes(found)) is expected


def test_a_runaway_needs_ten_minutes_of_readings():
    pit = curve(lambda m: 270 + 5 * m, 9)
    assert codes(problems(at(9), last_reading_at=at(9), pit=pit, setpoint_f=225)) == []


FALLING_PIT = curve(lambda m: 225 - m / 2, 30)


@pytest.mark.parametrize(
    ("fan", "maximum", "expected"),
    [
        (flat(30, 30), 30, True),  # capped at 30% on the device, this is the maximum
        (flat(25, 30), 30, True),
        (flat(24.9, 30), 30, False),
        (flat(30, 30), 100, False),
        (flat(100, 30), 100, True),
        (flat(30, 30, every=6), 30, True),  # three Drives: a log every 6 minutes
        (flat(30, 30, start=20), 30, False),  # only the last 10 minutes are known
        (curve(lambda m: 5 if m == 22 else 30, 30), 30, False),
        (flat(30, 18), 30, False),  # the fan's own data is old
        ([], 30, False),
    ],
)
def test_pit_falling_with_the_fan_at_its_maximum(fan, maximum, expected):
    found = problems(at(30), last_reading_at=at(30), pit=FALLING_PIT, setpoint_f=225, fan=fan, fan_max_percent=maximum)
    assert codes(found) == (["pit_falling_fan_max"] if expected else [])


def test_no_fan_problem_with_a_steady_pit_or_a_lid_pause():
    fan = flat(30, 30)
    steady = problems(at(30), last_reading_at=at(30), pit=flat(225, 30), fan=fan, fan_max_percent=30)
    assert steady == ()
    for pause in ((at(5), at(16)), (at(25), at(30))):
        found = problems(
            at(30), last_reading_at=at(30), pit=FALLING_PIT, fan=fan, fan_max_percent=30, lid_pauses=[pause]
        )
        assert found == ()


def test_stale_data_and_a_missing_control_probe_are_told_apart():
    pit = flat(225, 30)
    assert codes(problems(at(60), last_reading_at=at(57), pit=pit, drive_active=True)) == ["data_stale"]
    assert codes(problems(at(60), last_reading_at=None)) == ["data_stale"]
    assert codes(problems(at(60), last_reading_at=at(60), pit=pit, drive_active=True)) == ["control_probe_missing"]
    assert codes(problems(at(60), last_reading_at=at(60), pit=pit)) == []  # no Drive, so nothing is controlled


@pytest.mark.parametrize(("percent", "low"), [(None, False), (20, False), (19.9, True), (0, True)])
def test_battery(percent, low):
    assert codes(problems(T0, last_reading_at=T0, battery_percent=percent)) == (["battery_low"] if low else [])


# --- compare and downsample ---------------------------------------------------------------------
def test_compare_at_the_same_elapsed_time():
    now = curve(lambda m: 100 + m / 5, 310)
    then = [(t - 7 * 24 * HOUR, v - 5) for t, v in curve(lambda m: 100 + m / 5, 600)]
    found = compare(now, T0, then, T0 - 7 * 24 * HOUR)
    assert found.elapsed_s == 310 * MIN
    assert (found.current_f, found.earlier_f, found.difference_f) == pytest.approx((162, 157, 5))
    earlier = compare(now, T0, then, T0 - 7 * 24 * HOUR, elapsed_s=30.5 * MIN)
    assert earlier.current_f == pytest.approx(106.1)


def test_compare_where_a_cook_has_no_reading():
    now, then = flat(160, 100), [p for p in flat(150, 60) if not at(20) < p[0] < at(30)]
    assert compare(now, T0, then, T0).earlier_f is None  # the earlier cook had ended
    assert compare(now, T0, then, T0, elapsed_s=25 * MIN).difference_f is None  # in its gap
    assert compare(now, T0, then, T0, elapsed_s=101 * MIN) is None
    assert compare([], T0, then, T0) is None


@pytest.mark.parametrize("max_points", [4, 5, 60, 200])
@pytest.mark.parametrize("seed", range(5))
def test_downsample_keeps_the_ends_and_the_extremes(max_points, seed):
    rng = random.Random(seed)
    points = [(T0 + 7 * i, rng.gauss(225, 10)) for i in range(5000)]
    points[rng.randrange(5000)] = (T0 + 7 * 2500 + 1, 400.0)
    found = downsample(points, max_points)
    assert len(found) <= max_points
    assert set(found) <= set(points)
    assert (found[0], found[-1]) == (min(points), max(points))
    assert list(found) == sorted(found)
    values = [v for _, v in points]
    assert {min(values), max(values)} <= {v for _, v in found}


def test_downsample_leaves_a_short_series_alone():
    assert downsample(flat(1, 10), 60) == tuple(flat(1, 10))
    assert downsample([], 60) == ()
    with pytest.raises(ValueError):
        downsample(flat(1, 10), 3)


# --- the module ---------------------------------------------------------------------------------
def test_analysis_imports_only_the_models_and_reads_no_clock():
    source = Path(analysis.__file__).read_text(encoding="utf-8")
    local = [n.module for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ImportFrom) and n.level]
    assert local == ["models"]
    assert "import time" not in source and ".now(" not in source


def test_no_sentence_names_a_temperature():
    """Results are converted to the person's unit; a sentence would keep the wrong one."""
    tree = ast.parse(Path(analysis.__file__).read_text(encoding="utf-8"))
    sentences = [
        n.value
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id in ("_none", "Problem")
        for n in ast.walk(call)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    assert len(sentences) > 20
    assert not [s for s in sentences if " F" in s or "degree" in s]
