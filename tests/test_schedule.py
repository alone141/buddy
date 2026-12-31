import unittest
from datetime import datetime, timedelta, timezone, tzinfo

from buddy.schedule import ScheduleError, next_run

HOUR = timedelta(hours=1)


class Zone(tzinfo):
    """UTC+1, and UTC+2 in summer. 2031: forward 30 March 02:00 to 03:00, back 26 October 03:00 to 02:00."""

    start = datetime(2031, 3, 30, 1)  # UTC
    end = datetime(2031, 10, 26, 1)  # UTC

    def utcoffset(self, moment):
        return HOUR + self.dst(moment)

    def dst(self, moment):
        wall = moment.replace(tzinfo=None)
        if wall < self.start + HOUR or wall >= self.end + 2 * HOUR:
            return timedelta(0)
        if self.start + HOUR <= wall < self.start + 2 * HOUR:  # skipped: fold 0 uses the offset before the jump
            return HOUR if moment.fold else timedelta(0)
        if self.end + HOUR <= wall < self.end + 2 * HOUR:  # twice
            return timedelta(0) if moment.fold else HOUR
        return HOUR

    def fromutc(self, moment):
        utc = moment.replace(tzinfo=None)
        summer = self.start <= utc < self.end
        wall = utc + (2 * HOUR if summer else HOUR)
        return wall.replace(tzinfo=self, fold=int(self.end <= utc < self.end + HOUR))


ZONE = Zone()


def utc(*parts):
    return datetime(*parts, tzinfo=timezone.utc).timestamp()


def runs(spec, after, count):
    found = []
    for _ in range(count):
        after = next_run("cron", spec, after, tz=ZONE)
        found.append(datetime.fromtimestamp(after, timezone.utc).strftime("%m-%d %H:%M"))
    return found


class CronTests(unittest.TestCase):
    def check(self, spec, after, expected):
        got = next_run("cron", spec, after.replace(tzinfo=timezone.utc).timestamp(), tz=timezone.utc)
        self.assertEqual(datetime.fromtimestamp(got, timezone.utc).replace(tzinfo=None), expected, spec)

    def test_fields(self):
        after = datetime(2031, 5, 14, 10, 7, 30)  # a Wednesday
        for spec, expected in (
            ("* * * * *", datetime(2031, 5, 14, 10, 8)),
            ("*/15 * * * *", datetime(2031, 5, 14, 10, 15)),
            ("7 10 * * *", datetime(2031, 5, 15, 10, 7)),
            ("0 9 * * mon-fri", datetime(2031, 5, 15, 9)),
            ("0 9 * * SAT,sun", datetime(2031, 5, 17, 9)),
            ("0 9 * * 7", datetime(2031, 5, 18, 9)),
            ("0 9 * * fri-sun", datetime(2031, 5, 16, 9)),
            ("30 8-18/5 * * *", datetime(2031, 5, 14, 13, 30)),
            ("50/5 23 * * *", datetime(2031, 5, 14, 23, 50)),
            ("0 0 1 jan *", datetime(2032, 1, 1)),
            ("0 0 31 * *", datetime(2031, 5, 31)),
            ("0 0 29 2 *", datetime(2032, 2, 29)),
            ("0 0 20 * mon", datetime(2031, 5, 19)),  # both restricted: either is enough
            ("0 0 */2 * mon", datetime(2031, 5, 19)),  # a star makes it both: an odd day that is a Monday
        ):
            self.check(spec, after, expected)

    def test_strictly_after(self):
        self.check("0 9 * * *", datetime(2031, 5, 14, 9), datetime(2031, 5, 15, 9))

    def test_bad(self):
        for spec in ("", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8",
                     "*/0 * * * *", "5-1 * * * *", "a * * * *", "1,,2 * * * *", "-1 * * * *", "0 0 30 2 *", "@daily",
                     "１ * * * *"):
            with self.assertRaises(ScheduleError, msg=spec):
                next_run("cron", spec, 0.0, tz=timezone.utc)

    def test_skipped_hour_runs_once_after_the_jump(self):
        self.assertEqual(runs("30 2 * * *", utc(2031, 3, 28, 12), 3), ["03-29 01:30", "03-30 01:30", "03-31 00:30"])

    def test_repeated_hour_runs_once(self):
        self.assertEqual(runs("30 2 * * *", utc(2031, 10, 25, 12), 2), ["10-26 00:30", "10-27 01:30"])
        between = utc(2031, 10, 26, 1, 10)  # the second 02:10
        self.assertEqual(runs("30 2 * * *", between, 1), ["10-27 01:30"])

    def test_every_hour_follows_real_time(self):
        self.assertEqual(runs("0 * * * *", utc(2031, 10, 25, 23, 30), 4),
                         ["10-26 00:00", "10-26 01:00", "10-26 02:00", "10-26 03:00"])
        self.assertEqual(runs("0 * * * *", utc(2031, 3, 30, 0, 30), 3), ["03-30 01:00", "03-30 02:00", "03-30 03:00"])
        self.assertEqual(runs("*/30 * * * *", utc(2031, 3, 30, 0, 10), 3), ["03-30 00:30", "03-30 01:00", "03-30 01:30"])

    def test_local_zone_of_this_pc(self):
        after = datetime(2031, 5, 14, 10).timestamp()
        got = datetime.fromtimestamp(next_run("cron", "15 11 * * *", after))
        self.assertEqual(got, datetime(2031, 5, 14, 11, 15))


class OtherKindsTests(unittest.TestCase):
    def test_interval(self):
        self.assertEqual(next_run("interval", "600", 1000.0), 1600.0)
        self.assertEqual(next_run("interval", "600", 1000.0, anchor=1000.0), 1600.0)
        self.assertEqual(next_run("interval", "600", 5000.0, anchor=1000.0), 5200.0)  # misses are skipped, step kept
        self.assertEqual(next_run("interval", "600", 1000.0, anchor=1100.0), 1100.0)

    def test_interval_ignores_clock_changes(self):
        before = utc(2031, 3, 30, 0, 30)
        self.assertEqual(next_run("interval", "3600", before, tz=ZONE), before + 3600)

    def test_bad_interval(self):
        for spec in ("0", "59", "-60", "60.5", "", "1e9", "99999999999"):
            with self.assertRaises(ScheduleError, msg=spec):
                next_run("interval", spec, 0.0)

    def test_once(self):
        self.assertEqual(next_run("once", "2031-07-01T12:00", 0.0, tz=ZONE), utc(2031, 7, 1, 10))
        self.assertEqual(next_run("once", "2031-07-01T12:00+05:00", 0.0, tz=ZONE), utc(2031, 7, 1, 7))
        self.assertIsNone(next_run("once", "2031-07-01T12:00", utc(2031, 7, 1, 10), tz=ZONE))
        self.assertEqual(next_run("once", "2031-03-30T02:30", 0.0, tz=ZONE), utc(2031, 3, 30, 1, 30))
        with self.assertRaises(ScheduleError):
            next_run("once", "tomorrow", 0.0)

    def test_unknown_kind(self):
        with self.assertRaises(ScheduleError):
            next_run("weekly", "1", 0.0)


if __name__ == "__main__":
    unittest.main()
