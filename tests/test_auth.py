"""One-time links, renewal of an open page, sessions, the rate limit and the optional password."""

from __future__ import annotations

import hashlib
import secrets
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from buddy.audit import AuditLog
from buddy.config import Config
from buddy.record import Record
from buddy.store import Store
from buddy.web import auth as auth_module
from buddy.web.auth import (Auth, AuthError, RateLimiter, Session, client_name, hash_password, is_loopback, make_link,
                            remove_password, renewal_answer, save_link, set_password, verify_password)

GOOD = "violet harbour 9"
OTHER = "copper meadow 7"
HERE = "127.0.0.1"
AWAY = "192.0.2.7"
URL = "http://127.0.0.1:8765/"
ORIGIN = URL[:-1]
HOME = f"http://{'0' * 32}.localhost:8765/"  # the address of the start that runs


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class PasswordHashTest(unittest.TestCase):
    def test_uses_scrypt_with_a_fresh_salt(self) -> None:
        first, second = hash_password(GOOD), hash_password(GOOD)
        self.assertTrue(first.startswith("scrypt$32768$8$1$"))
        self.assertNotEqual(first, second)
        self.assertNotIn(GOOD, first)
        self.assertTrue(verify_password(GOOD, first) and verify_password(GOOD, second))
        self.assertFalse(verify_password(GOOD + " ", first))

    def test_damaged_or_missing_hash_never_matches(self) -> None:
        for stored in (None, "", "x", "scrypt$a$b$c$d$e", "plain$1$1$1$eA==$eA==", "scrypt$32768$8$1$!!$!!",
                       "scrypt$3$8$1$eA==$eA=="):
            self.assertFalse(verify_password("", stored), stored)
            self.assertFalse(verify_password(GOOD, stored), stored)

    def test_digests_are_compared_in_constant_time(self) -> None:
        stored = hash_password(GOOD)
        with mock.patch.object(auth_module.hmac, "compare_digest", wraps=auth_module.hmac.compare_digest) as compare:
            verify_password(OTHER, stored)
        self.assertEqual(compare.call_count, 1)


class RateLimiterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.limiter = RateLimiter(clock=self.clock)

    def test_waits_grow_but_have_an_upper_bound(self) -> None:
        waits = []
        for _ in range(20):
            self.assertEqual(self.limiter.begin("a"), 0)
            waits.append(self.limiter.begin("a") if len(waits) >= 4 else 0)
            self.clock.now += 61
        self.assertEqual(waits[4:9], [2, 4, 8, 16, 32])
        self.assertEqual(max(waits), 60)

    def test_attempts_during_the_wait_do_not_extend_it(self) -> None:
        for _ in range(5):
            self.limiter.begin("a")
        for _ in range(1000):
            self.assertGreater(self.limiter.begin("a"), 0)
        self.clock.now += 2
        self.assertEqual(self.limiter.begin("a"), 0)

    def test_clients_do_not_affect_each_other_and_success_clears(self) -> None:
        for _ in range(5):
            self.limiter.begin("a")
        self.assertGreater(self.limiter.begin("a"), 0)
        self.assertEqual(self.limiter.begin("b"), 0)
        self.limiter.success("a")
        self.assertEqual(self.limiter.begin("a"), 0)

    def test_old_misses_are_forgotten_and_memory_is_bounded(self) -> None:
        for _ in range(4):
            self.limiter.begin("a")
        self.clock.now += 901
        self.limiter.begin("a")
        self.assertEqual(self.limiter.begin("a"), 0)
        for number in range(5000):
            self.limiter.begin(f"client {number}")
        self.assertLessEqual(len(self.limiter._clients), 1024)

    def test_parallel_attempts_are_all_counted(self) -> None:
        passed = []
        threads = [threading.Thread(target=lambda: passed.append(self.limiter.begin("a") == 0)) for _ in range(40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(passed.count(True), 5)


class AuthTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.config = Config(path=self.folder / "config.toml", data_dir=self.folder)
        self.store = Store(self.folder / "buddy.db")
        self.addCleanup(self.store.close)
        self.audit = Record(AuditLog(self.config), self.store)
        self.limiter_clock = Clock()
        self.auth = Auth(self.store, self.audit, 12, RateLimiter(clock=self.limiter_clock))

    def find(self, session: Session) -> Session | None:
        return self.auth.find_session([session.token], session.proof)

    def refused(self, code: str, work: object, *args: object, **more: object) -> AuthError:
        with self.assertRaises(AuthError) as caught:
            work(*args, **more)  # type: ignore[operator]
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def everything_on_disk(self) -> bytes:
        return b"".join(path.read_bytes() for path in self.folder.rglob("*") if path.is_file() and path.name != ".lock")

    def test_session_token_and_password_are_never_stored_or_logged(self) -> None:
        set_password(self.store, GOOD, self.audit)
        session = self.auth.sign_in(GOOD, HERE)
        self.refused("wrong_password", self.auth.sign_in, OTHER, HERE)
        found = self.everything_on_disk()
        for secret in (session.token, session.proof, GOOD, OTHER):
            self.assertNotIn(secret.encode(), found)
        self.assertIsNotNone(self.find(session))

    def test_each_sign_in_makes_a_new_token(self) -> None:
        set_password(self.store, GOOD)
        first, second = self.auth.sign_in(GOOD, HERE), self.auth.sign_in(GOOD, HERE)
        self.assertNotEqual(first.token, second.token)
        self.assertNotIn(first.proof, (first.token, second.proof))
        for tokens, proof in ((["A" * 43], first.proof), ([first.key], first.proof), ([""], first.proof), ([], first.proof),
                              ([first.token], None), ([first.token], ""), ([first.token], second.proof),
                              ([first.token], first.token), ([second.token], first.proof)):
            self.assertIsNone(self.auth.find_session(tokens, proof))
        self.assertIsNotNone(self.auth.find_session(["junk", "B" * 43, first.token], first.proof))

    def test_sign_out_and_expiry_end_a_session(self) -> None:
        set_password(self.store, GOOD)
        session = self.auth.sign_in(GOOD, HERE)
        self.auth.sign_out(session)
        self.assertIsNone(self.find(session))
        clock = Clock()
        clock.now = 1.0
        old = Auth(self.store, self.audit, 1, clock=clock).sign_in(GOOD, AWAY)
        self.assertIsNone(self.find(old))

    def test_setting_or_removing_the_password_signs_everybody_else_out(self) -> None:
        mine, other = self.enter(), self.enter()
        link = self.token()
        self.refused("password_short", self.auth.change_password, "short", HERE)
        self.assertIsNotNone(self.find(other))
        fresh = self.auth.change_password(GOOD, HERE)
        for session in (mine, other):
            self.assertIsNone(self.find(session))
            self.refused("ended", self.renew, session.renewal)
        self.refused("link", self.auth.open_link, link, HERE, ORIGIN)
        self.assertIsNotNone(self.find(fresh))
        self.assertIsNotNone(self.find(self.auth.sign_in(GOOD, AWAY)))
        last = self.auth.remove_password(HERE)
        self.assertIsNone(self.find(fresh))
        self.assertIsNotNone(self.find(last))
        self.assertFalse(self.auth.has_password())
        for value in (GOOD, "", None):
            self.refused("wrong_password", self.auth.sign_in, value, AWAY)

    def test_first_time_setup_opens_only_on_a_new_database(self) -> None:
        self.auth.begin()
        self.assertTrue(self.store.get_setting(auth_module.SETUP_KEY))
        self.store.set_setting(auth_module.SETUP_KEY, None)
        set_password(self.store, GOOD)
        self.auth.begin()
        self.assertIsNone(self.store.get_setting(auth_module.SETUP_KEY), "a Buddy from before, with a password")
        remove_password(self.store, self.audit, "page")
        self.auth.begin()
        self.assertIsNone(self.store.get_setting(auth_module.SETUP_KEY))

    def test_set_password_from_the_command_line_ends_sessions(self) -> None:
        set_password(self.store, GOOD)
        session = self.auth.sign_in(GOOD, HERE)
        set_password(self.store, OTHER, self.audit)
        self.assertIsNone(self.find(session))

    def test_the_owner_is_never_locked_out(self) -> None:
        set_password(self.store, GOOD)
        for _ in range(5):
            self.refused("wrong_password", self.auth.sign_in, OTHER, HERE)
        error = self.refused("too_many", self.auth.sign_in, GOOD, HERE)
        self.assertEqual(error.status, 429)
        self.limiter_clock.now += error.retry_after
        self.auth.sign_in(GOOD, HERE)

    def test_a_known_browser_is_not_slowed_down_by_a_stranger(self) -> None:
        set_password(self.store, GOOD)
        device = self.auth.new_device()
        for _ in range(5):
            self.refused("wrong_password", self.auth.sign_in, OTHER, HERE)
        self.refused("too_many", self.auth.sign_in, GOOD, HERE, "made.up")
        self.refused("too_many", self.auth.sign_in, GOOD, HERE, device[:-1] + ("0" if device[-1] != "0" else "1"))
        self.auth.sign_in(GOOD, HERE, device)

    def test_odd_passwords_are_refused_without_an_error(self) -> None:
        set_password(self.store, GOOD)
        for value in (None, 5, ["x"], "", "x" * 5000):
            self.auth.limiter.success(HERE)
            self.refused("wrong_password", self.auth.sign_in, value, HERE)

    def test_weak_new_passwords_are_refused(self) -> None:
        for value, code in ((None, "password_short"), ("short", "password_short"), ("a" * 20, "password_simple"),
                            ("ab" * 600, "password_long")):
            self.refused(code, set_password, self.store, value)
        self.assertFalse(self.auth.has_password())

    # one-time links

    def token(self) -> str:
        return make_link(self.store, URL).partition("#open=")[2]

    def enter(self) -> Session:
        return self.auth.open_link(self.token(), HERE, ORIGIN)

    def test_a_link_works_once_here_only_with_or_without_a_password(self) -> None:
        for password in (None, GOOD):
            if password:
                set_password(self.store, password)
            token = self.token()
            self.assertNotIn(token.encode(), self.everything_on_disk())
            self.refused("link_local", self.auth.open_link, token, AWAY, ORIGIN)
            for wrong in ("wrong", "", None, 5, "x" * 43):
                self.auth.limiter.success("open_link:" + HERE)
                self.refused("link", self.auth.open_link, wrong, HERE, ORIGIN)
            session = self.auth.open_link(token, HERE, ORIGIN)
            self.assertIsNotNone(self.find(session))
            self.refused("link", self.auth.open_link, token, HERE, ORIGIN)
            self.auth.limiter.success("open_link:" + HERE)

    def test_a_link_is_for_one_address(self) -> None:
        """Another program on Buddy's usual port gets no use out of a link that a window brings there."""
        token = self.token()
        for origin in ("http://127.0.0.1:9999", "https://127.0.0.1:8765", "", "null"):
            self.refused("link", self.auth.open_link, token, HERE, origin)
        self.auth.open_link(token, HERE, ORIGIN)

    def test_a_link_dies_with_time_and_with_a_new_start(self) -> None:
        token = self.token()
        with mock.patch.object(self.auth, "_clock", lambda: time.time() + auth_module.LINK_SECONDS + 1):
            self.refused("link", self.auth.open_link, token, HERE, ORIGIN)
        self.auth.begin()
        self.refused("link", self.auth.open_link, token, HERE, ORIGIN)
        token = "m" * 43  # the page moves to another address and takes this one along
        save_link(self.store, hashlib.sha256(token.encode()).hexdigest(), URL, next_start=True)
        self.auth.begin()
        self.auth.open_link(token, HERE, ORIGIN)
        save_link(self.store, hashlib.sha256(token.encode()).hexdigest(), URL, next_start=True)
        self.auth.begin()
        self.auth.begin()
        self.refused("link", self.auth.open_link, token, HERE, ORIGIN)

    def test_two_quick_starts_both_open_a_window(self) -> None:
        first, second = self.token(), self.token()
        self.auth.open_link(first, HERE, ORIGIN)
        self.auth.open_link(second, HERE, ORIGIN)
        many = [self.token() for _ in range(auth_module.MAX_LINKS + 3)]
        self.assertEqual(len(self.store.get_setting(auth_module.LINKS_KEY)), auth_module.MAX_LINKS)
        self.refused("link", self.auth.open_link, many[0], HERE, ORIGIN)
        self.auth.open_link(many[-1], HERE, ORIGIN)

    def together(self, work: object, count: int = 8) -> list[object]:
        won: list[object] = []

        def attempt() -> None:
            try:
                won.append(work())  # type: ignore[operator]
            except AuthError:
                pass

        threads = [threading.Thread(target=attempt) for _ in range(count)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        return won

    def test_only_one_of_many_parallel_callers_gets_in(self) -> None:
        token = self.token()
        self.assertEqual(len(self.together(lambda: self.auth.open_link(token, HERE, ORIGIN))), 1)

    def test_links_from_several_processes_at_once_are_all_kept(self) -> None:
        self.assertEqual(len(self.together(self.token, 6)), 6)
        self.assertEqual(len(self.store.get_setting(auth_module.LINKS_KEY)), 6)

    def test_wrong_links_and_answers_cost_little(self) -> None:
        """Few log lines, and what is right always works."""
        token, session = self.token(), self.enter()

        def lines() -> int:
            return sum(path.read_bytes().count(b"\n") for path in (self.folder / "audit").glob("*.jsonl"))

        before = lines()
        for work, code in ((lambda: self.auth.open_link("x", HERE, ORIGIN), "link"), (lambda: self.auth.renew({}, HERE, ORIGIN, HOME), "renewal")):
            codes = set()
            for _ in range(50):
                with self.assertRaises(AuthError) as caught:
                    work()
                codes.add(caught.exception.code)
            self.assertEqual(codes, {code, "too_many"})
        self.assertLessEqual(lines() - before, 12)
        self.auth.open_link(token, HERE, ORIGIN)
        self.renew(session.renewal)

    def test_a_key_saved_during_a_password_change_does_not_survive_it(self) -> None:
        """F2: the session was checked before the change, and the key is saved after it."""
        for change in (lambda: set_password(self.store, OTHER), lambda: remove_password(self.store, self.audit, "x")):
            session = self.enter()
            checked = self.find(session)
            change()
            with mock.patch.object(self.auth, "still_valid", side_effect=AssertionError("the key was saved, if only for a moment")):
                self.refused("signed_out", self.auth.new_renewal, checked, HERE)
            self.assertEqual(self.live_keys(), [])

    def test_a_key_saved_during_a_sign_out_does_not_survive_it(self) -> None:
        """F2: here SESSION_KEY stays the same, because the others stay signed in."""
        session, other = self.enter(), self.enter()
        checked = self.find(session)
        self.auth.sign_out(session)
        self.refused("signed_out", self.auth.new_renewal, checked, HERE)
        self.assertEqual(self.live_keys(), [other.renewal["id"]])

    def test_signing_everybody_out_is_never_too_busy(self) -> None:
        """F2: a guest who saves keys as fast as it can must not hold up the owner."""
        session = self.enter()
        real = self.store.get_setting

        def busy(name: str, default: object = None) -> object:
            found = real(name, default)
            if name == auth_module.RENEWAL_KEY:  # somebody always writes between reading and saving
                self.store.set_setting(name, [*(found or []), {"id": secrets.token_hex(8), "key": "k", "until": time.time() + 99}])
            return found

        with mock.patch.object(self.store, "get_setting", busy):
            set_password(self.store, OTHER)
        self.assertIsNone(self.find(session))
        self.assertEqual(self.live_keys(), [])

    def test_nobody_keeps_a_key_from_before_a_change(self) -> None:
        """F2, with threads: a guest who asks for keys as fast as it can while the owner changes the password."""
        for round in range(4):
            session, stop = self.enter(), threading.Event()

            def ask() -> None:
                while not stop.is_set():
                    try:
                        found = self.find(session)
                        if found is None:
                            return
                        self.auth.new_renewal(found, HERE)
                    except AuthError:
                        return

            threads = [threading.Thread(target=ask) for _ in range(6)]
            for thread in threads:
                thread.start()
            time.sleep(0.2)
            if round % 2:
                self.auth.sign_out(session)
            else:
                set_password(self.store, OTHER)
            for thread in threads:
                thread.join(10)
            stop.set()
            self.assertEqual(self.live_keys(), [], "sign out" if round % 2 else "password")

    def live_keys(self) -> list[str]:
        return [item["id"] for item in self.store.get_setting(auth_module.RENEWAL_KEY) or [] if not item.get("ended")]

    def test_a_link_survives_a_log_that_cannot_be_written(self) -> None:
        token = self.token()
        with mock.patch.object(self.audit._audit, "write", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.auth.open_link(token, HERE, ORIGIN)
        self.auth.open_link(token, HERE, ORIGIN)

    def test_damaged_lists_in_the_store_let_nobody_in(self) -> None:
        for value in ("x", 5, {}, [1, None, {}], [{"sha256": None, "origin": ORIGIN, "until": "soon"}]):
            self.store.set_setting(auth_module.LINKS_KEY, value)
            self.store.set_setting(auth_module.RENEWAL_KEY, value)
            self.auth.limiter = RateLimiter()
            self.refused("link", self.auth.open_link, None, HERE, ORIGIN)
            self.refused("renewal", self.auth.renew, {"id": None, "nonce": self.auth.ask_renewal(HERE)}, HERE, ORIGIN, HOME)
            self.assertIsNotNone(self.find(self.enter()))

    # renewal of an open page

    def answer(self, renewal: dict[str, str] | None, nonce: str | None = None, origin: str = ORIGIN, key: str | None = None) -> dict[str, str]:
        assert renewal is not None
        nonce, page = nonce or self.auth.ask_renewal(HERE), "p" * 43
        return {"id": renewal["id"], "nonce": nonce, "page": page,
                "answer": renewal_answer(key or renewal["key"], "page", origin, renewal["id"], nonce, page)}

    def go(self, auth: Auth, renewal: dict[str, str], given: dict[str, str]) -> Session:
        """The page works out its link by itself and goes to the address of this start."""
        parts = (ORIGIN, given["id"], given["nonce"], given["page"])
        said = auth.renew(given, HERE, ORIGIN, HOME)
        self.assertEqual(said, {"home": HOME, "answer": renewal_answer(renewal["key"], "buddy", *parts, HOME)})
        token = renewal_answer(renewal["key"], "link", *parts)
        self.assertNotIn(token, str(said))
        return auth.open_link(token, HERE, HOME[:-1])

    def renew(self, renewal: dict[str, str] | None, **more: str) -> Session:
        assert renewal is not None
        return self.go(self.auth, renewal, self.answer(renewal, **more))

    def test_an_open_page_goes_on_after_a_restart(self) -> None:
        session = self.enter()
        again = Auth(self.store, self.audit)
        again.begin()
        self.assertIsNone(again.find_session([session.token], session.proof))
        fresh = self.go(again, session.renewal, self.answer(session.renewal, again.ask_renewal(HERE)))
        self.assertIsNotNone(again.find_session([fresh.token], fresh.proof))
        self.assertNotEqual(fresh.renewal, session.renewal)
        self.auth = again
        self.renew(fresh.renewal)

    def test_a_used_key_a_used_answer_and_a_foreign_question_are_refused(self) -> None:
        session = self.enter()
        given = self.answer(session.renewal)
        self.go(self.auth, session.renewal, given)
        self.refused("renewal", self.auth.renew, given, HERE, ORIGIN, HOME)  # heard and sent again
        self.refused("ended", self.renew, session.renewal)  # a stolen old key
        session = self.enter()
        used = self.auth.ask_renewal(HERE)
        self.refused("renewal", self.renew, session.renewal, nonce=used, key="k" * 43)
        self.refused("renewal", self.renew, session.renewal, nonce=used)  # each question counts once, also after a miss
        self.refused("renewal", self.renew, session.renewal, nonce="n" * 43)  # made up by another program
        self.auth.limiter = RateLimiter()
        late = self.auth.ask_renewal(HERE)
        with mock.patch.object(auth_module.time, "monotonic", return_value=time.monotonic() + auth_module.NONCE_SECONDS + 1):
            self.refused("renewal", self.renew, session.renewal, nonce=late)
        self.renew(session.renewal)

    def test_buddy_proves_that_a_key_has_ended(self) -> None:
        """F5: otherwise a page would have to believe it from anybody. Without the right answer it says nothing."""
        session = self.enter()
        set_password(self.store, GOOD)
        given = self.answer(session.renewal)
        error = self.refused("ended", self.auth.renew, given, HERE, ORIGIN, HOME)
        self.assertEqual(error.extra, {"answer": renewal_answer(session.renewal["key"], "ended", ORIGIN, given["id"], given["nonce"], given["page"])})
        error = self.refused("renewal", self.auth.renew, self.answer(session.renewal, key="k" * 43), HERE, ORIGIN, HOME)
        self.assertEqual(error.extra, {})

    def test_buddy_proves_itself_without_using_the_key_up(self) -> None:
        """G1: a page asks this after every break, before it sends anything."""
        session, page = self.enter(), "p" * 43
        for _ in range(3):
            self.assertEqual(self.auth.prove(session.renewal["id"], page, HERE, ORIGIN, "boot"),
                             renewal_answer(session.renewal["key"], "here", ORIGIN, session.renewal["id"], page, "boot"))
        for key_id, given in ((session.renewal["id"], "short"), (session.renewal["id"], "p\n" * 21 + "p"), (session.renewal["id"], None),
                              ("0" * 16, page), (None, page), ([], page)):
            self.assertIsNone(self.auth.prove(key_id, given, HERE, ORIGIN, "boot"))
        self.refused("link_local", self.auth.prove, session.renewal["id"], page, AWAY, ORIGIN, "boot")
        self.renew(session.renewal)
        self.assertIsNotNone(self.auth.prove(session.renewal["id"], page, HERE, ORIGIN, "boot"), "also with a key that has ended")

    def test_a_lost_answer_to_a_renewal_can_be_asked_for_again(self) -> None:
        """G3: for a minute, and only until the link was used."""
        session = self.enter()
        lost = self.answer(session.renewal)
        self.auth.renew(lost, HERE, ORIGIN, HOME)
        first = renewal_answer(session.renewal["key"], "link", ORIGIN, lost["id"], lost["nonce"], lost["page"])
        self.assertIsNotNone(self.find(self.renew(session.renewal)))
        self.refused("link", self.auth.open_link, first, HERE, HOME[:-1])  # the second answer replaced the first
        self.refused("ended", self.renew, session.renewal)
        session = self.enter()
        self.auth.renew(self.answer(session.renewal), HERE, ORIGIN, HOME)
        with mock.patch.object(self.auth, "_clock", lambda: time.time() + auth_module.REPEAT_SECONDS + 1):
            self.refused("ended", self.renew, session.renewal)
        session = self.enter()
        self.auth.renew(self.answer(session.renewal), HERE, ORIGIN, HOME)
        set_password(self.store, GOOD)
        self.refused("ended", self.renew, session.renewal)

    def test_an_answer_that_a_crash_took_away(self) -> None:
        """G3: Buddy ended right after it gave the answer. The link is void, so the key counts again."""
        session = self.enter()
        self.auth.renew(self.answer(session.renewal), HERE, ORIGIN, HOME)
        used = self.enter()
        self.renew(used.renewal)
        self.auth = Auth(self.store, self.audit)
        self.auth.begin()
        self.renew(session.renewal)
        self.refused("ended", self.renew, used.renewal)

    def test_an_answer_counts_only_for_the_address_it_was_given_at(self) -> None:
        """A program on Buddy's usual port passes on the question of a Buddy that had to use another port."""
        session = self.enter()
        self.refused("renewal", self.renew, session.renewal, origin="http://127.0.0.1:9999")
        self.renew(session.renewal)

    def test_renewal_works_on_this_computer_only(self) -> None:
        session = self.enter()
        self.refused("link_local", self.auth.ask_renewal, AWAY)
        self.refused("link_local", self.auth.renew, self.answer(session.renewal), AWAY, ORIGIN, HOME)
        self.assertIsNone(self.auth.new_renewal(session, AWAY))
        set_password(self.store, GOOD)
        self.assertIsNone(self.auth.sign_in(GOOD, AWAY).renewal)
        self.assertIsNotNone(self.auth.sign_in(GOOD, HERE).renewal)

    def test_of_two_answers_with_one_key_one_counts(self) -> None:
        session = self.enter()
        self.assertEqual(len(self.together(lambda: self.renew(session.renewal))), 1)

    def test_few_keys_and_questions_are_kept_and_they_end(self) -> None:
        first = self.enter()
        for _ in range(auth_module.MAX_RENEWALS):
            last = self.enter()
        self.assertEqual(len(self.live_keys()), auth_module.MAX_RENEWALS)
        self.refused("ended", self.renew, first.renewal)
        for _ in range(auth_module.MAX_NONCES + 50):
            self.auth.ask_renewal(HERE)
        self.assertEqual(len(self.auth._nonces), auth_module.MAX_NONCES)
        with mock.patch.object(self.auth, "_clock", lambda: time.time() + auth_module.RENEWAL_SECONDS + 1):
            self.refused("ended", self.renew, last.renewal)
        self.renew(last.renewal)
        for _ in range(auth_module.MAX_ENDED + 30):
            self.auth.new_renewal(last, HERE)
        self.assertLessEqual(len(self.store.get_setting(auth_module.RENEWAL_KEY)), auth_module.MAX_ENDED + auth_module.MAX_RENEWALS)

    def test_a_window_loaded_again_and_again_takes_only_its_own_place(self) -> None:
        """F6."""
        other, mine = self.enter(), self.enter()
        for _ in range(auth_module.MAX_RENEWALS + 5):
            last = self.auth.new_renewal(mine, HERE, "a" * 16)
        self.assertEqual(len(self.live_keys()), 2 + auth_module.KEYS_PER_WINDOW)
        self.assertIn(last["id"], self.live_keys())
        for _ in range(auth_module.MAX_RENEWALS + 5):  # without a name, and with many names
            self.auth.new_renewal(mine, HERE)
            self.auth.new_renewal(mine, HERE, secrets.token_hex(8))
        self.renew(other.renewal)

    def test_sign_out_ends_the_keys_of_the_session(self) -> None:
        session, other = self.enter(), self.enter()
        second = self.auth.new_renewal(session, HERE)
        self.auth.sign_out(session, [session.renewal["id"], 5, None, [], {}])
        self.assertIsNone(self.find(session))
        for renewal in (session.renewal, second):
            self.refused("ended", self.renew, renewal)
        self.renew(other.renewal)

    def test_ways_in_are_logged(self) -> None:
        session = self.enter()
        self.renew(session.renewal)
        log = "".join(path.read_text("utf-8") for path in (self.folder / "audit").glob("*.jsonl"))
        self.assertIn('"open_link"', log)
        self.assertIn('"renew"', log)
        for secret in (session.renewal["key"], session.proof, session.token):
            self.assertNotIn(secret, log)

    def test_a_sign_in_that_began_with_the_old_password_gets_no_session(self) -> None:
        """H3: the change happens after the old hash was checked and before the session is made."""
        set_password(self.store, GOOD)
        real = auth_module.verify_password

        def slow(password: str, stored: str | None) -> bool:
            ok = real(password, stored)
            set_password(self.store, OTHER)
            return ok

        with mock.patch.object(auth_module, "verify_password", slow):
            self.refused("password_changed", self.auth.sign_in, GOOD, HERE)
        self.assertEqual(self.store._con().execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

    def test_addresses(self) -> None:
        self.assertEqual(client_name("::ffff:192.0.2.7"), "192.0.2.7")
        self.assertEqual(client_name("2001:db8::1"), client_name("2001:db8::ffff"))
        self.assertNotEqual(client_name("2001:db8::1"), client_name("2001:db8:0:1::1"))
        for address, local in (("127.0.0.1", True), ("::1", True), ("::ffff:127.0.0.1", True), ("192.0.2.7", False),
                               ("", False), ("localhost.example", False)):
            self.assertEqual(is_loopback(address), local, address)


if __name__ == "__main__":
    unittest.main()
