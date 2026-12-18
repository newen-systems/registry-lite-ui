import http.server
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
import poller as P  # noqa: E402
import usage as U  # noqa: E402
import bin as B  # noqa: E402
import registry as R  # noqa: E402
import server as S  # noqa: E402
import gitlab as G  # noqa: E402
import pypi as Y  # noqa: E402

IDX = "application/vnd.oci.image.index.v1+json"
IMG = "application/vnd.oci.image.manifest.v1+json"
D = lambda c: "sha256:" + c * 64  # noqa: E731


class FakeClient:
    """Records every call. Manifests: an index A with children B and C, and image manifests with one config and one layer."""
    def __init__(self):
        self.calls = []
        b = lambda blobs: ('{"config":{"digest":"%s"},"layers":[{"digest":"%s"}]}' % blobs).encode()  # noqa: E731
        self.m = {
            D("a"): (('{"manifests":[{"digest":"%s"},{"digest":"%s"}]}' % (D("b"), D("c"))).encode(), IDX, D("a")),
            D("b"): (b((D("1"), D("2"))), IMG, D("b")),
            D("c"): (b((D("3"), D("4"))), IMG, D("c")),
        }

    def manifest(self, repo, ref, head=False):
        return self.m[ref if ref in self.m else D("a")]

    def call(self, method, path, headers=None, body=None, ok=(200,)):
        self.calls.append((method, path))
        status = 201
        return status, {}, b""


class Names(unittest.TestCase):
    def test_repo(self):
        for good in ["a", "a/b", "a-b/c.d_e", "team/app__x", "a" * 255]:
            R.check_repo(good)
        for bad in ["", "A", "a//b", "/a", "a/", "a b", "-a", "a..b", "../x", "a" * 256, "a/b?x=1", "a%2fb"]:
            with self.assertRaises(R.RegistryError, msg=bad):
                R.check_repo(bad)

    def test_ref(self):
        for good in ["latest", "v1.2.3", "_x", D("a"), "a" * 128]:
            R.check_ref(good)
        for bad in ["", ".x", "-x", "a" * 129, "a/b", "sha256:abc", "x y", "a@b"]:
            with self.assertRaises(R.RegistryError, msg=bad):
                R.check_ref(bad)

    def test_delete_needs_digest(self):
        c = FakeClient()
        with self.assertRaises(R.RegistryError):
            R.delete(c, "a/b", "latest")


class Copy(unittest.TestCase):
    def test_children_and_blobs_before_index(self):
        c = FakeClient()
        digest = R.copy(c, "src/app", "latest", "dst/app", "v1")
        self.assertEqual(digest, D("a"))
        puts = [p for m, p in c.calls if m == "PUT"]
        # both child manifests are put by digest, then the index under the requested tag, last
        self.assertEqual(puts, [f"/v2/dst/app/manifests/{D('b')}", f"/v2/dst/app/manifests/{D('c')}", "/v2/dst/app/manifests/v1"])
        order = [p for m, p in c.calls]
        # each child's blobs are mounted before that child's manifest is put
        self.assertLess(order.index(f"/v2/dst/app/blobs/uploads/?mount={D('2')}&from=src/app"), order.index(puts[0]))
        self.assertLess(order.index(f"/v2/dst/app/blobs/uploads/?mount={D('4')}&from=src/app"), order.index(puts[1]))

    def test_same_repo_mounts_nothing(self):
        c = FakeClient()
        R.copy(c, "a/b", "latest", "a/b", "copy")
        self.assertFalse([p for m, p in c.calls if "blobs" in p])

    def test_move_same_repo_refused(self):
        c = FakeClient()
        with self.assertRaises(R.RegistryError):
            R.move(c, "a/b", "t", "a/b", "u")


class StaticFiles(unittest.TestCase):
    def test_every_served_file_exists(self):
        for path, (name, ctype) in S.FILES.items():
            self.assertTrue((S.STATIC / name).is_file(), path)
        self.assertEqual(S.FILES["/favicon.svg"][1], "image/svg+xml")


class Csrf(unittest.TestCase):
    def setUp(self):
        self.cfg = S.Config({})
        self.h = {"Content-Type": "application/json", "X-CSRF-Token": self.cfg.csrf, "Host": "ui:8080"}

    def test_good(self):
        self.assertTrue(S.csrf_ok(self.cfg, self.h))
        self.assertTrue(S.csrf_ok(self.cfg, {**self.h, "Origin": "http://ui:8080"}))

    def test_bad(self):
        self.assertFalse(S.csrf_ok(self.cfg, {**self.h, "X-CSRF-Token": "x"}))
        self.assertFalse(S.csrf_ok(self.cfg, {k: v for k, v in self.h.items() if k != "X-CSRF-Token"}))
        self.assertFalse(S.csrf_ok(self.cfg, {**self.h, "Content-Type": "text/plain"}))
        self.assertFalse(S.csrf_ok(self.cfg, {**self.h, "Origin": "http://evil.example"}))


class Paths(unittest.TestCase):
    def test_location_host_is_dropped(self):
        self.assertEqual(R.local_path("http://evil.example/v2/a/blobs/uploads/u?_state=x"), "/v2/a/blobs/uploads/u?_state=x")

    def test_non_v2_path_refused(self):
        c = R.Client("http://registry:5000")
        with self.assertRaises(R.RegistryError):
            c.open("GET", "/admin")


def make_cert(d, san):
    """Self-signed cert for the given subjectAltName, written to d. Returns (cert, key)."""
    cert, key = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=test",
                    "-addext", f"subjectAltName={san}", "-keyout", key, "-out", cert], check=True, capture_output=True)
    return cert, key


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class Tls(unittest.TestCase):
    def serve(self, san):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        cert, key = make_cert(d, san)
        ctx = S.server_context(cert, key)
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        httpd = S.BoundedServer(("127.0.0.1", 0), S.make_handler(S.Config({})), 8)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return cert, httpd.server_address[1]

    def test_leaf_as_ca_is_trusted(self):
        cert, port = self.serve("DNS:localhost")
        c = R.Client(f"https://localhost:{port}", cafile=cert)
        self.assertEqual(c.call("GET", "/v2/x", ok=(404,))[0], 404)  # the UI answers 404 for unknown paths

    def test_without_ca_is_refused(self):
        cert, port = self.serve("DNS:localhost")
        c = R.Client(f"https://localhost:{port}")
        with self.assertRaises(R.RegistryError) as e:
            c.call("GET", "/v2/x")
        self.assertIn("TLS verification failed", e.exception.message)

    def test_name_not_in_san_says_so(self):
        cert, port = self.serve("DNS:other.example.internal")
        c = R.Client(f"https://localhost:{port}", cafile=cert)
        with self.assertRaises(R.RegistryError) as e:
            c.call("GET", "/v2/x")
        self.assertIn("subjectAltName", e.exception.message)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Diff(unittest.TestCase):
    def test_new_retagged_deleted_unchanged(self):
        old = {"a:1": "d1", "a:2": "d2", "a:3": "d3"}
        new = {"a:1": "d1", "a:2": "dX", "a:4": "d4"}
        got = {(e["type"], e["ref"]) for e in P.diff(old, new, 5)}
        self.assertEqual(got, {("retagged", "a:2"), ("new", "a:4"), ("deleted", "a:3")})

    def test_retag_keeps_previous_digest(self):
        (e,) = P.diff({"a:1": "d1"}, {"a:1": "d2"}, 5)
        self.assertEqual((e["prev"], e["digest"]), ("d1", "d2"))


class StateTests(unittest.TestCase):
    def state(self, **kw):
        return P.State(clock=kw.pop("clock", Clock()), **kw)

    def test_empty_repositories_are_the_scanned_ones_with_no_tags(self):
        st = self.state()
        st.update({"a", "b", "c"}, {"a:1": "d1"})  # b and c were walked completely and have no tags
        self.assertEqual(st.empty, {"b", "c"})
        st.update({"b"}, {"b:2": "d2"})  # a push into b makes it non-empty
        self.assertEqual(st.empty, {"c"})
        st.update({"a"}, {})  # the last tag of a is deleted
        self.assertEqual(st.empty, {"a", "c"})
        st.update(set(), {}, gone={"c"})  # c left the catalog
        self.assertEqual(st.empty, {"a"})
        st.update(set(), {})  # a repository that was not walked this time keeps what is known about it
        self.assertEqual(st.empty, {"a"})

    def test_no_events_before_baseline(self):
        s = self.state()
        s.update({"a"}, {"a:1": "d1"})
        self.assertEqual(len(s.events), 0)
        s.mark_baselined()
        s.update({"a"}, {"a:1": "d2", "a:2": "d3"})
        self.assertEqual(sorted(e["type"] for e in s.events), ["new", "retagged"])

    def test_partial_scan_does_not_delete_other_repos(self):
        s = self.state()
        s.update({"a", "b"}, {"a:1": "d1", "b:1": "d2"})
        s.mark_baselined()
        s.update({"a"}, {"a:1": "d1"})
        self.assertIn("b:1", s.tags)
        s.update({"a"}, {"a:1": "d1"}, gone={"b"})
        self.assertNotIn("b:1", s.tags)
        self.assertEqual([e["type"] for e in s.events], ["deleted"])

    def test_event_count_cap(self):
        s = self.state(max_events=5)
        s.mark_baselined()
        for i in range(50):
            s.update({"a"}, {"a:1": f"d{i}"})
        self.assertEqual(len(s.events), 5)
        self.assertEqual(s.events[-1]["seq"], 50)

    def test_event_age_cap(self):
        clk = Clock()
        s = self.state(clock=clk, max_age=100, keep=0)
        s.mark_baselined()
        s.update({"a"}, {"a:1": "d1"})
        clk.now += 101
        s.update({"a"}, {"a:1": "d1"})
        self.assertEqual(len(s.events), 0)

    def test_persistence_round_trip_and_atomic_write(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        s = P.State(path, clock=Clock())
        s.mark_baselined()
        s.update({"a"}, {"a:1": "d1"})
        s.save(force=True)
        self.assertEqual(os.listdir(d), ["state.json"])  # no temp file left behind
        t = P.State(path, clock=Clock())
        self.assertEqual((t.tags, list(t.events), t.seq, t.baselined), (s.tags, list(s.events), s.seq, True))
        mtime = os.stat(path).st_mtime_ns
        s.save(force=True)  # unchanged content is not rewritten
        self.assertEqual(os.stat(path).st_mtime_ns, mtime)

    def test_save_is_rate_limited(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        clk = Clock()
        s = P.State(os.path.join(d, "state.json"), save_every=30, clock=clk)
        s.mark_baselined()
        s.update({"a"}, {"a:1": "d1"})
        s.save()
        first = open(s.path).read()
        s.update({"a"}, {"a:1": "d2"})
        s.save()
        self.assertEqual(open(s.path).read(), first)
        clk.now += 31
        s.save()
        self.assertNotEqual(open(s.path).read(), first)

    def test_corrupt_file_is_ignored_and_load_applies_caps(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        open(path, "w").write("{broken")
        open(os.path.join(d, ".state-leftover"), "w").write("x")
        s = P.State(path)
        self.assertEqual((s.tags, len(s.events)), ({}, 0))
        self.assertEqual(os.listdir(d), ["state.json"])


class FakeRegistry:
    def __init__(self, repos):
        self.repos, self.heads = repos, 0

    def catalog(self):
        return list(self.repos)

    def tags(self, r):
        return list(self.repos[r])

    def manifest(self, r, t, head=False):
        self.heads += head
        if not head:  # a read by digest, for the kind
            return b"{}", "", t
        return b"", "", self.repos[r][t]


class PollerTests(unittest.TestCase):
    def test_work_per_cycle_is_capped_and_resumes(self):
        reg = FakeRegistry({f"r{i}": {"t": f"d{i}"} for i in range(10)})
        st = P.State(clock=Clock())
        p = P.Poller(reg, st, max_tags=3)
        p.cycle()
        self.assertEqual(reg.heads, 3)
        self.assertFalse(st.baselined)
        for _ in range(3):
            p.cycle()
        self.assertTrue(st.baselined)
        self.assertEqual(len(st.tags), 10)

    def test_detects_changes_after_baseline(self):
        reg = FakeRegistry({"a": {"1": "d1"}})
        st = P.State(clock=Clock())
        p = P.Poller(reg, st, max_tags=100)
        p.cycle()
        reg.repos["a"]["2"] = "d2"
        reg.repos["a"]["1"] = "dX"
        p.cycle()
        del reg.repos["a"]
        p.cycle()
        self.assertEqual(sorted((e["type"], e["ref"]) for e in st.events), [("deleted", "a:1"), ("deleted", "a:2"), ("new", "a:2"), ("retagged", "a:1")])

    def test_records_index_and_kind_once_per_digest(self):
        helm = '{"config":{"mediaType":"application/vnd.cncf.helm.config.v1+json"}}'
        image = '{"config":{"mediaType":"application/vnd.oci.image.config.v1+json"}}'
        other = '{"config":{"mediaType":"application/vnd.example.thing.v1+json"}}'
        bodies = {D("1"): (image, IMG), D("2"): (helm, IMG), D("3"): (other, IMG), D("4"): ("{}", IDX)}

        class Reg(FakeRegistry):
            gets = []

            def manifest(self, r, t, head=False):
                if t.startswith("sha256:"):
                    self.gets.append(t)
                    return bodies[t][0].encode(), bodies[t][1], t
                return b"", bodies[self.repos[r][t]][1], self.repos[r][t]
        reg = Reg({"a": {"image": D("1"), "chart": D("2"), "art": D("3"), "multi": D("4"), "alias": D("1")}})
        st = P.State(clock=Clock())
        p = P.Poller(reg, st, max_tags=100)
        p.cycle()
        self.assertEqual({d: (v["index"], v["kind"]) for d, v in st.meta.items()},
                         {D("1"): (False, "image"), D("2"): (False, "helm"), D("3"): (False, "artifact"), D("4"): (True, "image")})
        self.assertEqual(sorted(reg.gets), [D("1"), D("2"), D("3"), D("4")])  # a repeated digest is read once. The index is read once, for its seed time, not for its kind
        p.cycle()
        self.assertEqual(len(reg.gets), 4)  # known digests are never read again

    def test_unreadable_manifest_is_tried_again_next_cycle(self):
        class Reg(FakeRegistry):
            bad = True

            def manifest(self, r, t, head=False):
                if t.startswith("sha256:"):
                    if self.bad:
                        raise R.RegistryError(500, "boom")
                    return b'{"config":{"mediaType":"application/vnd.cncf.helm.config.v1+json"}}', IMG, t
                return b"", IMG, self.repos[r][t]
        reg = Reg({"a": {"t": D("1")}})
        st = P.State(clock=Clock())
        p = P.Poller(reg, st)
        p.cycle()
        self.assertEqual((st.meta, len(st.tags)), ({}, 1))
        reg.bad = False
        p.cycle()
        self.assertEqual(st.traits(D("1")), {"index": False, "kind": "helm"})

    def test_hostile_manifest_does_not_stall_the_poller(self):
        deep = b"[" * 100000  # nested far past the recursion limit
        class Reg(FakeRegistry):
            gets = 0

            def manifest(self, r, t, head=False):
                if t.startswith("sha256:"):
                    self.gets += 1
                    return deep, IMG, t
                return b"", IMG, self.repos[r][t]
        reg = Reg({"a": {"bad": D("1"), "ok": D("2")}})
        st = P.State(clock=Clock())
        p = P.Poller(reg, st)
        p.cycle()
        self.assertEqual(len(st.tags), 2)  # the cycle finished
        self.assertEqual(st.traits(D("1")), {"index": False, "kind": "artifact"})
        p.cycle()
        self.assertEqual(reg.gets, 2)  # each digest was read once, the unreadable one is not retried
        with self.assertRaises(R.RegistryError):
            R.json_load(deep)

    def test_meta_is_saved_and_loaded(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        st = P.State(os.path.join(d, "state.json"), clock=Clock())
        st.learn(D("1"), False, "helm")
        st.save(force=True)
        self.assertEqual(P.State(os.path.join(d, "state.json"), clock=Clock()).traits(D("1")), {"index": False, "kind": "helm"})

    def test_push_in_progress_polls_in_bursts(self):
        class Reg(FakeRegistry):
            def tags(self, r):
                if r not in self.repos:  # in the catalog with layers only: the tag list is 404 until the manifest
                    raise R.RegistryError(404, "registry said 404 NAME_UNKNOWN")
                return super().tags(r)

            def catalog(self):
                return [*self.repos, "pushing"]
        reg = Reg({"a": {"1": "d1"}})
        st = P.State(clock=Clock())
        p = P.Poller(reg, st, interval=60, burst=5, burst_max=600)
        self.assertEqual(p.wait_for(0), 60)
        p.cycle()
        self.assertTrue(st.baselined)  # a repository that cannot be read does not hold off the first full pass, or no event ever fires
        self.assertEqual((set(p.pending), p.wait_for(0)), ({"pushing"}, 5))
        self.assertEqual(p.wait_for(1), 120)  # a failing registry backs off, burst or not
        first = p.pending["pushing"]
        p.cycle()
        self.assertEqual(p.pending["pushing"], first)  # the burst window runs from when the push was first seen
        p.pending["pushing"] -= 599
        self.assertEqual(p.wait_for(0), 5)
        p.pending["pushing"] -= 1  # a push that never finished goes back to the interval
        self.assertEqual(p.wait_for(0), 60)
        p.pending["pushing"] = first
        p.burst = 0  # UI_POLL_BURST=0 turns it off
        self.assertEqual(p.wait_for(0), 60)
        reg.repos["pushing"] = {"1": "d2"}
        p.cycle()
        self.assertEqual(p.pending, {})
        p.pushing("other")  # opened in the UI before the walk saw it: the burst starts now
        self.assertTrue(p.kick.is_set())
        p.kick.clear()
        p.pushing("other")  # asked again: no extra walk
        self.assertFalse(p.kick.is_set())

    def test_burst_window_survives_a_cycle_that_stops_early(self):
        class Reg(FakeRegistry):
            def tags(self, r):
                if r == "z-pushing":
                    raise R.RegistryError(404, "registry said 404 NAME_UNKNOWN")
                return super().tags(r)

            def catalog(self):
                return [*self.repos, "z-pushing"]
        reg = Reg({f"r{i}": {"t": f"d{i}"} for i in range(4)})
        p = P.Poller(reg, P.State(clock=Clock()), max_tags=100)
        p.cycle()
        first = p.pending["z-pushing"]
        p.max_tags = 2  # the budget runs out before the walk reaches z-pushing
        p.cycle()
        self.assertEqual(p.pending, {"z-pushing": first})  # kept with its first-seen time, so UI_POLL_BURST_MAX still bounds it

    def test_poller_survives_errors(self):
        class Down(FakeRegistry):
            def catalog(self):
                raise R.RegistryError(502, "registry unreachable")
        p = P.Poller(Down({}), P.State(clock=Clock()), interval=0)
        p.kick.set()
        t = threading.Thread(target=p.run, daemon=True)
        t.start()
        t.join(0.3)
        self.assertTrue(t.is_alive())
        p.stop.set()
        p.kick.set()


class ThrottleTests(unittest.TestCase):
    def test_repeated_errors_collapse(self):
        clk = Clock()
        th = P.Throttle(every=600, clock=clk)
        with self.assertLogs("poller", "INFO") as cm:
            for _ in range(100):
                th.error("registry", "poll failed: down")
                clk.now += 1
            clk.now += 600
            th.error("registry", "poll failed: down")
            th.error("registry", "poll failed: other")
            th.ok("registry")
        self.assertEqual(len(cm.output), 4)  # first, reminder with count, state change, recovery
        self.assertIn("repeated 99 more times", cm.output[1])


class Bounded(unittest.TestCase):
    def test_excess_connections_are_closed_without_a_reply(self):
        cfg = S.Config({"UI_MAX_SSE": "2"})
        srv = S.BoundedServer(("127.0.0.1", 0), S.make_handler(cfg), 2)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        held = [socket.create_connection(("127.0.0.1", port)) for _ in range(2)]  # idle connections hold the slots
        self.addCleanup(lambda: [h.close() for h in held])
        time.sleep(0.3)
        c = socket.create_connection(("127.0.0.1", port))
        self.addCleanup(c.close)
        c.settimeout(3)
        self.assertEqual(c.recv(100), b"")

    def test_sse_clients_are_capped(self):
        cfg = S.Config({"UI_MAX_SSE": "1"})
        self.assertTrue(cfg.sse_slots.acquire(blocking=False))
        self.assertFalse(cfg.sse_slots.acquire(blocking=False))



class Upstream:
    """A scripted registry: GET answers come from a table of path -> (status, headers, body)."""
    def __init__(self, table):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers, body = table.get(self.path, (404, {}, b"{}"))
                self.send_response(status)
                for k, v in {**headers, "Content-Length": str(len(body))}.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class Hostile(unittest.TestCase):
    """A registry response is not trusted."""
    def upstream(self, table):
        u = Upstream(table)
        self.addCleanup(u.close)
        return R.Client(u.url)

    def test_paging_loop_is_cut(self):
        link = {"Link": '</v2/_catalog?n=1000>; rel="next"'}
        c = self.upstream({"/v2/_catalog?n=1000": (200, link, b'{"repositories":["a"]}')})
        with self.assertRaises(R.RegistryError) as e:
            c.catalog()
        self.assertIn("paging", e.exception.message)

    def test_oversized_response_is_refused(self):
        c = self.upstream({"/v2/a/manifests/t": (200, {}, b"x" * 2048)})
        old, R.MAX_BODY = R.MAX_BODY, 1024
        self.addCleanup(setattr, R, "MAX_BODY", old)
        with self.assertRaises(R.RegistryError) as e:
            c.manifest("a", "t")
        self.assertIn("too large", e.exception.message)

    def test_manifest_must_match_its_digest(self):
        body = b'{"layers":[]}'
        good = "sha256:" + __import__("hashlib").sha256(body).hexdigest()
        c = self.upstream({"/v2/a/manifests/t": (200, {"Docker-Content-Digest": D("0")}, body),
                           f"/v2/a/manifests/{D('1')}": (200, {"Docker-Content-Digest": D("1")}, body),
                           f"/v2/a/manifests/{good}": (200, {}, body)})
        for ref in ("t", D("1")):
            with self.assertRaises(R.RegistryError, msg=ref):
                c.manifest("a", ref)
        self.assertEqual(c.manifest("a", good)[2], good)

    def test_sha512_manifests_are_hashed_too(self):
        body = b'{"schemaVersion":2}'
        lie = "sha512:" + "ab" * 64
        good = "sha512:" + __import__("hashlib").sha512(body).hexdigest()
        c = self.upstream({"/v2/a/manifests/t": (200, {"Docker-Content-Digest": lie}, body),
                           "/v2/a/manifests/u": (200, {"Docker-Content-Digest": good}, body)})
        with self.assertRaises(R.RegistryError):
            c.manifest("a", "t")
        self.assertEqual(c.manifest("a", "u")[2], good)

    def test_digests_from_a_manifest_are_checked(self):
        bad = json.dumps({"manifests": [{"digest": "../../x"}], "layers": [{"digest": "sha256:zz"}]}).encode()
        with self.assertRaises(R.RegistryError):
            R.children(bad, IDX)
        with self.assertRaises(R.RegistryError):
            R.blobs(bad)

    def test_error_text_never_carries_the_credentials(self):
        u = Upstream({"/v2/a/manifests/t": (500, {}, json.dumps({"errors": [{"code": "X", "message": "echo Basic cmVndXNlcjpjYW5hcnktMTIzNA== canary-1234\nFORGED"}]}).encode())})
        self.addCleanup(u.close)
        c = R.Client(u.url, "reguser", "canary-1234")
        with self.assertRaises(R.RegistryError) as e:
            c.manifest("a", "t")
        self.assertNotIn("canary", e.exception.message)
        self.assertNotIn("cmVnd", e.exception.message)

    def test_many_small_pages_are_cut(self):
        table = {}
        for i in range(30):
            link = {"Link": f'</v2/_catalog?last={i + 1}>; rel="next"'}
            table["/v2/_catalog?n=1000" if i == 0 else f"/v2/_catalog?last={i}"] = (200, link, json.dumps({"repositories": [f"r{i}/{j}" for j in range(1000)]}).encode())
        c = self.upstream(table)
        old, R.MAX_ITEMS = R.MAX_ITEMS, 5000
        self.addCleanup(setattr, R, "MAX_ITEMS", old)
        with self.assertRaises(R.RegistryError) as e:
            c.catalog()
        self.assertIn("too large", e.exception.message)

    def test_credentials_are_redacted_before_the_message_is_cut(self):
        pw = "p" * 16 + "q" * 16
        msg = "x" * 140 + pw  # the password straddles the old 200 character cut
        u = Upstream({"/v2/a/manifests/t": (500, {}, json.dumps({"errors": [{"code": "X", "message": msg}]}).encode())})
        self.addCleanup(u.close)
        c = R.Client(u.url, "reguser", pw)
        with self.assertRaises(R.RegistryError) as e:
            c.manifest("a", "t")
        self.assertNotIn("ppppp", e.exception.message)
        self.assertIn("[redacted]", e.exception.message)

    def test_catalog_drops_invalid_names_and_header_digest_is_checked(self):
        c = self.upstream({"/v2/_catalog?n=1000": (200, {}, json.dumps({"repositories": ["ok/app", "BAD", "x" * 300, 5]}).encode()),
                           "/v2/ok/app/manifests/t": (200, {"Docker-Content-Digest": "not-a-digest"}, b"{}")})
        self.assertEqual(c.catalog(), ["ok/app"])
        with self.assertRaises(R.RegistryError):
            c.manifest("ok/app", "t", head=True)

    def test_json_must_be_an_object(self):
        with self.assertRaises(R.RegistryError):
            R.json_load(b"[1]")

    def test_registry_url_is_validated(self):
        for bad in ["file:///etc/passwd", "ftp://h", "http://u:p@h:5000", "http://:p@h:5000", "http://h:5000#frag", "http://h:5000/x", "http://h?x=1", "registry:5000"]:
            with self.assertRaises(ValueError, msg=bad):
                R.Client(bad)

    def test_dot_dot_path_refused(self):
        c = R.Client("http://registry:5000")
        with self.assertRaises(R.RegistryError):
            c.open("GET", "/v2/a/../../x")

    def test_self_referencing_index_stops(self):
        class Loop(FakeClient):
            def manifest(self, repo, ref, head=False):
                return self.m[D("a")][0].replace(D("b").encode(), D("a").encode()), IDX, D("a")
        c = Loop()
        with self.assertRaises(R.RegistryError) as e:
            R.copy(c, "s/a", "latest", "d/a", "latest")
        self.assertIn("nesting", e.exception.message)

    def test_delete_keeps_an_independently_tagged_child(self):
        class Tagged(FakeClient):
            tags = lambda self, repo: ["index", "standalone"]  # noqa: E731
            delete_enabled = lambda self: True  # noqa: E731

            def manifest(self, repo, ref, head=False):
                return self.m[D("b") if ref == "standalone" else ref if ref in self.m else D("a")]
        gone = R.delete(Tagged(), "app", D("a"), with_children=True)
        self.assertEqual(gone, [D("a"), D("c")])


class ChildOfAnIndex(unittest.TestCase):
    """A digest that is also a child of a tagged index must not be deleted, or the index breaks for that platform."""
    def client(self):
        class C(FakeClient):
            tags = lambda self, repo: ["1.36", "certcheck"]  # noqa: E731
            delete_enabled = lambda self: True  # noqa: E731

            def manifest(self, repo, ref, head=False):
                return self.m[{"1.36": D("a"), "certcheck": D("b")}.get(ref, ref)]
        return C()

    def test_delete_of_a_child_is_refused_with_409(self):
        c, child = self.client(), D("b")
        with self.assertRaises(R.RegistryError) as e:
            R.delete(c, "test/busybox", child)
        self.assertEqual(e.exception.status, 409)
        self.assertIn("1.36", e.exception.message)
        self.assertEqual([m for m, _ in c.calls if m == "DELETE"], [])

    def test_the_index_itself_and_unrelated_digests_can_be_deleted(self):
        c = self.client()
        self.assertEqual(R.delete(c, "test/busybox", D("a")), [D("a")])

    def test_move_of_a_child_is_refused_before_anything_is_copied(self):
        c = self.client()
        with self.assertRaises(R.RegistryError) as e:
            R.move(c, "test/busybox", "certcheck", "other/busybox", "certcheck")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(c.calls, [])

    def test_a_grandchild_is_protected_through_an_untagged_middle_index(self):
        mid, leaf = D("7"), D("8")
        top = json.dumps({"manifests": [{"digest": mid, "mediaType": IDX, "platform": {"os": "linux", "architecture": "arm64"}}]}).encode()
        middle = json.dumps({"manifests": [{"digest": leaf, "mediaType": IMG}]}).encode()

        class C(FakeClient):
            tags = lambda self, repo: ["a"]  # noqa: E731
            delete_enabled = lambda self: True  # noqa: E731

            def manifest(self, repo, ref, head=False):
                return {"a": (top, IDX, D("6")), D("6"): (top, IDX, D("6")), mid: (middle, IDX, mid), leaf: (b"{}", IMG, leaf)}[ref]
        c = C()
        with self.assertRaises(R.RegistryError) as e:
            R.delete(c, "test/busybox", leaf)
        self.assertEqual(e.exception.status, 409)
        self.assertIn("(linux/arm64)", e.exception.message)
        self.assertEqual([m for m, _ in c.calls if m == "DELETE"], [])

    def test_message_text_is_controlled(self):
        evil = {"platform": {"os": "\x1b[31mred\nDeletion SUCCEEDED", "architecture": "amd64"}}
        self.assertEqual(R.platform_of(evil), "unknown/amd64")
        parents = {f"t{i}": "linux/amd64" for i in range(40)}
        child = D("b")
        with self.assertRaises(R.RegistryError) as e:
            R.refuse_parents(parents, child)
        self.assertIn("and 35 more", e.exception.message)
        self.assertLessEqual(len(e.exception.message), R.MAX_MESSAGE)

    def test_a_manifests_value_of_the_wrong_type_fails_closed(self):
        for bad in (b'{"manifests":{"digest":"x"}}', b'{"manifests":["x"]}'):
            with self.assertRaises(R.RegistryError) as e:
                R.child_entries(bad)
            self.assertEqual(e.exception.status, 502)

    def test_platform_is_named(self):
        self.assertEqual(R.platform_of({"platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}}), "linux/arm64/v8")
        self.assertEqual(R.platform_of({}), "")


class State2(unittest.TestCase):
    def test_wrong_shape_is_ignored(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        for text in ['{"v":1,"since":1,"baselined":true,"seq":1,"tags":{"a:1":5},"events":[]}',
                     '{"v":1,"since":1,"baselined":true,"seq":1,"tags":{},"events":[{"ref":1}]}', "[]"]:
            with open(path, "w") as f:
                f.write(text)
            s = P.State(path)
            self.assertEqual((s.tags, len(s.events), s.baselined), ({}, 0, False), text)

    def test_state_dir_is_used_only_when_writable(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        self.assertEqual(S.Config({"UI_STATE_DIR": d}).state.path, os.path.join(d, "state.json"))
        with self.assertLogs("ui", "WARNING"):
            self.assertIsNone(S.Config({"UI_STATE_DIR": os.path.join(d, "missing")}).state.path)
        self.assertIsNone(S.Config({"UI_STATE_DIR": ""}).state.path)

    def test_error_log_is_one_line(self):
        th = P.Throttle()
        with self.assertLogs("poller", "WARNING") as cm:
            th.error("registry", "bad\n2026-01-01 FAKE line\x1b[31m")
        self.assertEqual(len(cm.output[0].splitlines()), 1)


class BigRepo(unittest.TestCase):
    def test_one_repository_larger_than_the_budget(self):
        reg = FakeRegistry({"app": {f"t{i:02d}": f"d{i}" for i in range(10)}, "b": {"1": "x"}})
        st = P.State(clock=Clock())
        p = P.Poller(reg, st, max_tags=4)
        heads = []
        for _ in range(5):
            before = reg.heads
            p.cycle()
            heads.append(reg.heads - before)
        self.assertLessEqual(max(heads), 4)
        self.assertTrue(st.baselined)
        self.assertEqual(len(st.tags), 11)
        self.assertEqual(list(st.events), [])


    def test_empty_repositories_and_exact_multiples_do_not_stall(self):
        reg = FakeRegistry({"a": {f"t{i}": f"d{i}" for i in range(4)}, "b": {}, "c": {"1": "x"}, "d": {}})
        st = P.State(clock=Clock())
        p = P.Poller(reg, st, max_tags=4)
        for _ in range(4):
            p.cycle()
        self.assertTrue(st.baselined)
        self.assertEqual(len(st.tags), 5)


class Resilience(unittest.TestCase):
    def test_a_repository_with_a_hostile_tag_list_is_skipped_not_fatal(self):
        class Reg(FakeRegistry):
            def tags(self, r):
                if r == "a":
                    raise R.RegistryError(400, "registry list is too large")
                return super().tags(r)
        reg = Reg({"a": {}, "b": {"1": "d1"}})
        st = P.State(clock=Clock())
        P.Poller(reg, st, max_tags=10).cycle()
        self.assertIn("b:1", st.tags)

    def test_tag_lists_keep_only_valid_strings(self):
        u = Upstream({"/v2/a/tags/list?n=1000": (200, {}, json.dumps({"tags": ["ok", 5, {"x": 1}, "bad tag"]}).encode()),
                      "/v2/b/tags/list?n=1000": (200, {}, b'{"tags":"abc"}')})
        self.addCleanup(u.close)
        c = R.Client(u.url)
        self.assertEqual(c.tags("a"), ["ok"])
        with self.assertRaises(R.RegistryError) as e:
            c.tags("b")
        self.assertEqual(e.exception.status, 400)  # the poller skips a 400 and goes on

    def test_oversized_state_is_not_written_and_save_waits_for_the_lock(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        s = P.State(os.path.join(d, "state.json"), clock=Clock())
        s.mark_baselined()
        old, P.MAX_STATE_BYTES = P.MAX_STATE_BYTES, 10
        self.addCleanup(setattr, P, "MAX_STATE_BYTES", old)
        with self.assertLogs("poller", "WARNING") as cm:
            s.save(force=True)
            s.save(force=True)
        self.assertEqual(len(cm.output), 1)  # one warning, not one per save
        self.assertEqual(os.listdir(d), [])
        P.MAX_STATE_BYTES = old
        with s.write_lock:
            s.save(force=True, wait=0.1)  # gives up instead of hanging behind a stuck writer
        self.assertEqual(os.listdir(d), [])
        s.save(force=True)
        self.assertEqual(os.listdir(d), ["state.json"])

    def test_progress_ticks_the_watchdog(self):
        reg = FakeRegistry({"a": {f"t{i}": "d" for i in range(5)}})
        p = P.Poller(reg, P.State(clock=Clock()), max_tags=10)
        p.last_tick = 0
        p.scan("a", 10)
        self.assertGreater(p.last_tick, 0)


TOKEN = "glpat-test-token-value"
DELETE_TOKEN = "glpat-test-delete-token"


def upload(i, name, version, project=7, created="2026-10-01T10:00:00.000Z"):
    return {"id": i, "name": name, "version": version, "package_type": "pypi", "project_id": project, "project_path": f"grp/p{project}",
            "created_at": created, "last_downloaded_at": None, "_links": {"web_path": f"/grp/p{project}/-/packages/{i}"},
            "pipeline": {"id": 99, "ref": "main", "sha": "a" * 40}}


class FakeGitLab(http.server.BaseHTTPRequestHandler):
    """Group 5 (grp) with 250 uploads over three pages, files for upload 1, and a PEP 503 page for one project."""
    packages = [upload(1, "PyYAML", "6.0.2"), upload(2, "pyyaml", "6.0.3"), upload(3, "bad name!", "1"),
                *[upload(10 + i, f"pkg{i}", "1.0") for i in range(247)]]
    calls = []
    public = False  # whether the group index answers without a login
    deleted = []  # (token, path) of each DELETE

    def log_message(self, *a):
        pass

    def answer(self, status, body, ctype="application/json", headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        FakeGitLab.calls.append(url.path)
        basic = self.headers.get("Authorization", "")
        if url.path == "/api/v4/groups/5/-/packages/pypi/simple" and FakeGitLab.public:
            return self.answer(200, b"<html></html>", "text/html")
        if self.headers.get("PRIVATE-TOKEN") != TOKEN and not basic.startswith("Basic ") and not FakeGitLab.public:
            return self.answer(401, {"message": "401 Unauthorized"})
        if url.path == "/api/v4/groups/grp":
            return self.answer(200, {"id": 5, "full_path": "grp"})
        if url.path in ("/api/v4/projects/grp%2Fp7", "/api/v4/projects/7"):
            return self.answer(200, {"id": 7, "path_with_namespace": "grp/p7"})
        if url.path == "/api/v4/projects/7/packages":  # a project's list does not name the project in each row
            rows = [{k: v for k, v in p.items() if k not in ("project_id", "project_path")} for p in self.packages if p["project_id"] == 7][:100]
            return self.answer(200, rows, headers=[("X-Next-Page", "")])
        if url.path == "/api/v4/groups/5/packages":
            page, per = int(q["page"][0]), int(q["per_page"][0])
            rows = self.packages[(page - 1) * per: page * per]
            more = page * per < len(self.packages)
            return self.answer(200, rows, headers=[("X-Next-Page", str(page + 1) if more else "")])
        if url.path == "/api/v4/projects/7/packages/1/package_files":
            return self.answer(200, [{"file_name": "PyYAML-6.0.2-cp39-cp39-manylinux_2_17_x86_64.manylinux2014_x86_64.whl", "size": 737360,
                                      "file_sha256": "3b" * 32, "created_at": "2026-10-01T10:00:00.000Z"},
                                     {"file_name": "PyYAML-6.0.2.tar.gz", "size": 1000, "file_sha256": "zz", "created_at": "x"},
                                     {"file_name": "../etc/passwd", "size": 1}])
        if url.path == "/api/v4/projects/7/packages/pypi/simple/pyyaml":
            return self.answer(200, b'<a href="https://g/api/v4/projects/7/packages/pypi/files/3b/PyYAML-6.0.2-cp39-cp39-manylinux_2_17_x86_64.manylinux2014_x86_64.whl#sha256=3b" '
                                    b'data-requires-python="&gt;=3.8">x</a><a href="files/1/PyYAML-6.0.2.tar.gz#sha256=1">y</a>', "text/html")
        self.answer(404, {"message": "404 Not Found"})


    def do_DELETE(self):
        FakeGitLab.deleted.append((self.headers.get("PRIVATE-TOKEN"), self.path))
        if self.headers.get("PRIVATE-TOKEN") != DELETE_TOKEN:
            return self.answer(403, {"message": "403 Forbidden"})
        if self.path == "/api/v4/projects/7/packages/2":  # already deleted by someone else
            return self.answer(404, {"message": "404 Not Found"})
        self.send_response(204)
        self.end_headers()


def serve_fake(handler):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd



class PypiSource(unittest.TestCase):
    """The optional PyPI source: off without GITLAB_URL, and behind a login when an auth proxy is in front."""
    @classmethod
    def setUpClass(cls):
        cls.gl = serve_fake(FakeGitLab)
        cls.base = f"http://127.0.0.1:{cls.gl.server_address[1]}"
        cls.env = {"PYPI_INDEX_URL": f"{cls.base}/api/v4/groups/grp/-/packages/pypi/simple", "GITLAB_TOKEN": TOKEN}

    @classmethod
    def tearDownClass(cls):
        cls.gl.shutdown()

    def serve(self, env):
        cfg = S.Config(env)
        if cfg.pypi:
            cfg.pypi.poller.cycle()
        srv = S.BoundedServer(("127.0.0.1", 0), S.make_handler(cfg), 8)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return cfg, srv.server_address[1]

    def get(self, port, path, extra=""):
        c = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.addCleanup(c.close)
        c.sendall(f"GET {path} HTTP/1.0\r\nHost: t\r\n{extra}\r\n".encode())
        out = b""
        while chunk := c.recv(65536):
            out += chunk
        head, _, body = out.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), body

    def test_off_without_gitlab(self):
        cfg, port = self.serve({})
        self.assertIsNone(cfg.pypi)
        self.assertEqual(self.get(port, "/api/pypi/packages")[0], 404)
        _, port = self.serve({"UI_LOGIN_URL": "/oauth2/start"})  # behind a proxy, still no PyPI: 404, not a crash
        self.assertEqual(self.get(port, "/api/pypi/packages")[0], 404)

    def test_locked_config_names_no_group(self):
        cfg = S.Config({**self.env, "UI_LOGIN_URL": "/oauth2/start"})
        cfg.client.delete_enabled = lambda: True  # /api/config asks the registry, and there is none here
        cfg.pypi.poller.cycle()
        srv = S.BoundedServer(("127.0.0.1", 0), S.make_handler(cfg), 8)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        self.assertEqual(json.loads(self.get(port, "/api/config")[1])["pypi"], {"locked": True})  # no host, no group
        opened = json.loads(self.get(port, "/api/config", "X-Forwarded-Email: a@example.internal\r\n")[1])["pypi"]
        self.assertEqual((opened["ref"], opened["kind"], opened["indexAuth"]), ("grp", "group", "token"))

    def test_packages_files_and_index_auth(self):
        cfg, port = self.serve(self.env)
        status, body = self.get(port, "/api/pypi/packages")
        self.assertEqual((status, len(json.loads(body)["packages"])), (200, 249))
        status, body = self.get(port, "/api/pypi/files?id=1&project=999&name=zzz")  # project and name come from the catalog
        self.assertEqual(json.loads(body)[0]["requires"], ">=3.8")
        self.assertEqual(self.get(port, "/api/pypi/files?id=424242")[0], 404)  # not an upload of this group
        self.assertEqual(cfg.pypi.config()["indexAuth"], "token")  # the fake answers 401 without a login

    def test_login_guards_pypi_only(self):
        _, port = self.serve({**self.env, "UI_LOGIN_URL": "/oauth2/start"})
        for path in ("/api/pypi/packages", "/api/pypi/files?id=1", "/api/pypi/seq"):
            self.assertEqual(self.get(port, path)[0], 401, path)
        self.assertEqual(self.get(port, "/api/pypi/packages", "X-Forwarded-Email: a@example.internal\r\n")[0], 200)
        _, port = self.serve({**self.env, "UI_LOGIN_URL": "/oauth2/start", "UI_PYPI_PUBLIC": "true"})
        self.assertEqual(self.get(port, "/api/pypi/packages")[0], 200)

    def test_public_group_needs_no_token(self):
        FakeGitLab.public = True
        self.addCleanup(setattr, FakeGitLab, "public", False)
        cfg, port = self.serve({**self.env, "GITLAB_TOKEN": ""})
        status, body = self.get(port, "/api/pypi/packages")
        self.assertEqual((status, len(json.loads(body)["packages"])), (200, 249))
        self.assertEqual(cfg.pypi.config()["indexAuth"], "none")
        FakeGitLab.public = False
        with self.assertRaises(G.GitLabError) as e:  # the group turned private: no token, so reads fail (the poller logs it)
            cfg.pypi.poller.cycle()
        self.assertIn("token", e.exception.message)
        self.assertEqual(len(cfg.pypi.catalog.snapshot()["packages"]), 249)  # the last list stays

    def test_errors_say_what_to_fix(self):
        c = G.Client(self.base, "a-deploy-token")  # GitLab answers a deploy token 401 on the REST API, as for no token
        with self.assertRaises(G.GitLabError) as e:
            c.scope("project", "7")
        self.assertIn("deploy token", e.exception.message)
        c = G.Client(self.base, TOKEN)
        with self.assertRaises(G.GitLabError) as e:  # a project path given where a group is expected
            c.scope("group", "grp/p7")
        self.assertIn("/api/v4/projects/<id or path>/packages/pypi/simple", e.exception.message)

    def test_config_is_checked(self):
        bad_urls = ("g.example", f"{self.base}/api/v4/groups/grp/packages/pypi/simple", f"{self.base}/api/v4/projects/7/-/packages/pypi/simple",
                    f"{self.base}/api/v4/users/7/packages/pypi/simple", "javascript:alert(1)")
        for change in [{"PYPI_INDEX_URL": u} for u in bad_urls] + [{"UI_PYPI_PUBLIC_URL": "javascript:x"}, {"UI_PYPI_INDEX_AUTH": "maybe"}]:
            with self.assertRaises(ValueError, msg=change):
                Y.Source({**self.env, **change})

    def test_index_url_forms(self):
        cases = {
            "https://g.example/api/v4/groups/10/-/packages/pypi/simple": ("https://g.example", "group", "10"),
            "https://g.example/api/v4/groups/team%2Fpython/-/packages/pypi": ("https://g.example", "group", "team/python"),
            "https://g.example/gitlab/api/v4/projects/104/packages/pypi/simple/": ("https://g.example/gitlab", "project", "104"),
            "http://g.example:8080/api/v4/projects/pub%2Fpkgs/packages/pypi/simple": ("http://g.example:8080", "project", "pub/pkgs"),
        }
        for url, want in cases.items():
            self.assertEqual(G.parse_index(url), want, url)
        self.assertEqual(Y.index_url({"GITLAB_URL": "https://g.example/", "GITLAB_GROUP": "team/python"}),  # the 0.2.0 settings still work
                         "https://g.example/api/v4/groups/team%2Fpython/-/packages/pypi/simple")

    def test_project_index(self):
        cfg, port = self.serve({**self.env, "PYPI_INDEX_URL": f"{self.base}/api/v4/projects/grp%2Fp7/packages/pypi/simple"})
        status, body = self.get(port, "/api/pypi/packages")
        snap = json.loads(body)
        self.assertEqual((status, snap["scope"]), (200, {"kind": "project", "id": 7, "path": "grp/p7"}))
        self.assertEqual({p["project"] for p in snap["packages"]}, {"grp/p7"})  # filled in from the project, which the rows leave out
        self.assertTrue(cfg.pypi.config()["index"].endswith("/api/v4/projects/7/packages/pypi/simple"))

    def test_delete_takes_its_own_token(self):
        FakeGitLab.deleted = []
        cfg, _ = self.serve(self.env)  # the read token alone: delete is off, and the read token is never used for it
        self.assertFalse(cfg.pypi.config()["delete"])
        _, post = S.routes(cfg)
        with self.assertRaises(R.RegistryError) as e:
            post["/api/pypi/delete"]({"ids": [1]})
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(FakeGitLab.deleted, [])
        cfg, _ = self.serve({**self.env, "GITLAB_DELETE_TOKEN": DELETE_TOKEN})
        self.assertTrue(cfg.pypi.config()["delete"])
        out = S.routes(cfg)[1]["/api/pypi/delete"]({"ids": [1, 2, 424242, 1]})
        self.assertEqual([(r["id"], r["status"]) for r in out["results"]], [(1, "deleted"), (2, "skipped"), (424242, "skipped")])
        self.assertEqual(FakeGitLab.deleted, [(DELETE_TOKEN, "/api/v4/projects/7/packages/1"), (DELETE_TOKEN, "/api/v4/projects/7/packages/2")])
        self.assertIsNone(cfg.pypi.catalog.upload(1))  # gone from the list before the next read of GitLab
        for bad in ([], list(range(101)), ["1"], [True], "1"):
            with self.assertRaises(R.RegistryError, msg=bad):
                S.routes(cfg)[1]["/api/pypi/delete"]({"ids": bad})

    def test_config_without_a_registry_still_offers_pypi_delete(self):
        cfg, _ = self.serve({**self.env, "GITLAB_DELETE_TOKEN": DELETE_TOKEN, "REGISTRY_URL": "http://127.0.0.1:1"})
        out = S.routes(cfg)[0]["/api/config"]({})  # PyPI only: no registry to probe, and the config must not fail
        self.assertIsNone(out["deleteEnabled"])
        self.assertTrue(out["pypi"]["delete"])

    def test_delete_refused_by_gitlab_says_why(self):
        cfg, _ = self.serve({**self.env, "GITLAB_DELETE_TOKEN": "a-read-only-token"})
        out = S.routes(cfg)[1]["/api/pypi/delete"]({"ids": [1]})["results"]
        self.assertEqual(out[0]["status"], "failed")
        self.assertIn("api scope and the Maintainer role", out[0]["error"])
        self.assertIsNotNone(cfg.pypi.catalog.upload(1))

    def test_wheel_tags(self):
        d = G.describe("x-1.0-cp312-cp312-manylinux_2_17_x86_64.musllinux_1_1_x86_64.whl")
        self.assertEqual([(p["os"], p["arch"]) for p in d["platforms"]], [("linux (musl) 1.1+", "x86_64"), ("linux glibc 2.17+", "x86_64")])
        self.assertEqual(G.describe("numpy-2.1.0-cp312-cp312-win_amd64.whl")["platforms"], [{"os": "windows", "arch": "amd64"}])


class Http(unittest.TestCase):
    def serve(self, env=None, conns=8):
        cfg = S.Config(env or {})
        srv = S.BoundedServer(("127.0.0.1", 0), S.make_handler(cfg), conns)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return cfg, srv.server_address[1]

    def talk(self, port, request, timeout=5):
        c = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.addCleanup(c.close)
        c.sendall(request)
        out = b""
        while chunk := c.recv(4096):
            out += chunk
        return out

    def post(self, port, cfg_csrf, length, body=b"{}", extra=""):
        return self.talk(port, (f"POST /api/copy HTTP/1.0\r\nHost: t\r\nContent-Type: application/json\r\nX-CSRF-Token: {cfg_csrf}\r\n"
                                f"Content-Length: {length}\r\n{extra}\r\n").encode() + body)

    def test_body_framing_is_strict(self):
        cfg, port = self.serve()
        status = lambda out: out.split(b"\r\n")[0].split(b" ")[1]  # noqa: E731
        self.assertEqual(status(self.post(port, cfg.csrf, "-1", b"x" * 100)), b"411")
        self.assertEqual(status(self.post(port, cfg.csrf, "abc")), b"411")
        self.assertEqual(status(self.post(port, cfg.csrf, "2", extra="Transfer-Encoding: chunked\r\n")), b"411")
        self.assertEqual(status(self.post(port, cfg.csrf, "5000", b"x" * 5000)), b"413")
        self.assertEqual(status(self.post(port, cfg.csrf, "2")), b"400")  # well formed, but no src/dst keys
        self.assertEqual(status(self.post(port, "wrong", "2")), b"403")

    def test_login_guards_changes(self):
        status = lambda out: out.split(b"\r\n")[0].split(b" ")[1]  # noqa: E731
        cfg, port = self.serve()  # no auth proxy: CSRF is the only gate
        self.assertEqual(status(self.post(port, "wrong", "2")), b"403")
        cfg, port = self.serve({"UI_LOGIN_URL": "/oauth2/start"})
        self.assertEqual(status(self.post(port, cfg.csrf, "2")), b"401")  # anonymous
        self.assertEqual(status(self.post(port, cfg.csrf, "2", extra="X-Forwarded-Email: a@example.internal\r\n")), b"400")  # past the guard
        self.assertEqual(S.user_of({"X-Forwarded-User": "u1"}), "u1")
        self.assertEqual(S.user_of({}), "")

    def test_headers_and_methods(self):
        srv, port = self.serve()
        out = self.talk(port, b"GET /nope HTTP/1.0\r\nHost: t\r\n\r\n")
        self.assertIn(b" 404 ", out.split(b"\r\n")[0])
        for h in (b"Content-Security-Policy", b"X-Content-Type-Options", b"Cross-Origin-Resource-Policy: same-origin", b"Referrer-Policy"):
            self.assertIn(h, out)
        out = self.talk(port, b"PUT /api/copy HTTP/1.0\r\nHost: t\r\n\r\n")
        self.assertIn(b" 405 ", out.split(b"\r\n")[0])
        self.assertIn(b"application/json", out)

    def test_sse_slot_is_freed_when_the_client_hangs_up(self):
        cfg, port = self.serve({"UI_MAX_SSE": "1"})

        def connect():
            c = socket.create_connection(("127.0.0.1", port), timeout=5)
            self.addCleanup(c.close)
            c.sendall(b"GET /api/events HTTP/1.0\r\nHost: t\r\n\r\n")
            return c, c.recv(200).split(b"\r\n")[0]
        first, status = connect()
        self.assertIn(b" 200 ", status)
        self.assertIn(b" 503 ", connect()[1])  # the only slot is taken
        first.close()
        time.sleep(1.5)  # not the 15 s heartbeat
        self.assertIn(b" 200 ", connect()[1])

    def test_a_slow_operation_keeps_its_connection(self):
        old, S.BODY_SECS = S.BODY_SECS, 1
        self.addCleanup(setattr, S, "BODY_SECS", old)
        orig = R.copy
        R.copy = lambda *a: (time.sleep(3), D("a"))[1]
        self.addCleanup(setattr, R, "copy", orig)
        cfg, port = self.serve()
        body = json.dumps({"src": "a", "srcRef": "t", "dst": "b", "dstRef": "t"})
        out = self.post(port, cfg.csrf, str(len(body)), body.encode())
        self.assertIn(b" 200 ", out.split(b"\r\n")[0])

    def test_host_names(self):
        self.assertEqual([S.host_only(h) for h in ("ui:8080", "UI.Example", "[::1]:8080", "[::1]", "localhost:80")],
                         ["ui", "ui.example", "[::1]", "[::1]", "localhost"])

    def test_host_allowlist(self):
        srv, port = self.serve({"UI_ALLOWED_HOSTS": "ui.example, [::1]"})
        self.assertIn(b" 421 ", self.talk(port, b"GET /nope HTTP/1.0\r\nHost: evil.example\r\n\r\n").split(b"\r\n")[0])
        self.assertIn(b" 404 ", self.talk(port, b"GET /nope HTTP/1.0\r\nHost: UI.example:8080\r\n\r\n").split(b"\r\n")[0])
        self.assertIn(b" 200 ", self.talk(port, b"GET /healthz HTTP/1.0\r\nHost: 127.0.0.1:8080\r\n\r\n").split(b"\r\n")[0])

    def test_slow_header_is_cut_off(self):
        old, S.HEADER_SECS = S.HEADER_SECS, 1
        self.addCleanup(setattr, S, "HEADER_SECS", old)
        srv, port = self.serve()
        c = socket.create_connection(("127.0.0.1", port), timeout=6)
        self.addCleanup(c.close)
        start = time.monotonic()
        try:  # one byte every 0.4 s never trips the 15 s socket timeout
            for b in b"GET /healthz HTTP/1.0\r\nX-Slow: ":
                c.sendall(bytes([b]))
                time.sleep(0.4)
        except OSError:
            pass
        self.assertLess(time.monotonic() - start, 6)
        try:
            self.assertEqual(c.recv(100), b"")
        except ConnectionResetError:
            pass  # closed with unread data pending: also a close


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class TlsOverflow(unittest.TestCase):
    def test_overflow_does_not_block_the_listener(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        cert, key = make_cert(d, "DNS:localhost")
        srv = S.BoundedServer(("127.0.0.1", 0), S.make_handler(S.Config({})), 1)
        srv.socket = S.server_context(cert, key).wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        holder = socket.create_connection(("127.0.0.1", port))  # takes the only slot, never handshakes
        time.sleep(0.3)
        extra = socket.create_connection(("127.0.0.1", port))  # overflow, must be dropped at once
        time.sleep(0.3)
        holder.close()
        extra.close()
        time.sleep(0.5)
        c = R.Client(f"https://localhost:{port}", cafile=cert)
        self.assertEqual(c.call("GET", "/v2/x", ok=(404,))[0], 404)



class Routes(unittest.TestCase):
    """The JSON API handlers, called directly against a fake registry client."""
    def setUp(self):
        class C(FakeClient):
            tags = lambda self, repo: ["latest", "other"]  # noqa: E731
            delete_enabled = lambda self: True  # noqa: E731
            catalog = lambda self: ["b/app", "a/app"]  # noqa: E731

            def call(self, method, path, headers=None, body=None, ok=(200,)):
                super().call(method, path)
                if method != "GET":
                    return 201, {}, b""
                return 200, {}, b'{"os":"linux","architecture":"arm64","extra":1}'
        self.cfg = S.Config({})
        self.cfg.client = C()
        self.get, self.post = S.routes(self.cfg)

    def test_reads(self):
        self.assertEqual(self.get["/api/repos"]({}), ["a/app", "b/app"])
        tags = self.get["/api/tags"]({"repo": ["a/app"]})
        self.assertEqual([t["tag"] for t in tags], ["latest", "other"])
        self.assertEqual([(t["index"], t["kind"]) for t in tags], [(True, None), (True, None)])  # FakeClient answers every ref with the index
        self.cfg.state.learn(D("a"), True, "image")
        self.assertEqual(self.get["/api/tags"]({"repo": ["a/app"]})[0]["kind"], "image")
        with self.assertRaises(R.RegistryError):
            self.get["/api/tags"]({})
        with self.assertRaises(ValueError):
            S.Config({"UI_POLL_BURST": "-1"})
        def pushing(repo):
            raise R.RegistryError(404, "registry said 404 NAME_UNKNOWN: repository name not known to registry")
        self.cfg.client.tags = pushing  # layers uploaded, manifest not yet
        with self.assertRaises(R.RegistryError) as e:
            self.get["/api/tags"]({"repo": ["a/app"]})
        self.assertEqual(e.exception.status, 404)
        self.assertIn("push in progress", e.exception.message)
        self.assertEqual(self.get["/api/recent"]({"limit": ["-5"]})["events"], [])

    def test_a_restored_tag_keeps_its_time_before_the_walk_records_it(self):
        self.cfg.state.mark_restored("a/app:latest", D("a"), 1000, 900)  # Restore pushed it back, no walk yet
        self.assertEqual(self.get["/api/tags"]({"repo": ["a/app"]})[0]["changed"], 1000)  # not null, which sorts as newest
        self.cfg.state.mark_restored("a/app:latest", D("b"), 1000, 900)  # another digest there now: unknown
        self.assertIsNone(self.get["/api/tags"]({"repo": ["a/app"]})[0]["changed"])

    def test_tagnames_lists_helm_repositories(self):
        self.cfg.state.update({"charts/app", "img/app"}, {"charts/app:1.0": D("1"), "img/app:1": D("2"), "img/app:2": D("3")})
        self.cfg.state.learn(D("1"), False, "helm")
        self.cfg.state.learn(D("2"), False, "image")  # D("3") not read yet: no kind, so not a chart
        out = self.get["/api/tagnames"]({})
        self.assertEqual(out["helm"], ["charts/app"])
        self.assertEqual(out["repos"], {"charts/app": ["1.0"], "img/app": ["1", "2"]})
        self.assertTrue(self.get["/api/config"]({})["deleteEnabled"])
        # the pull host: the explicit setting, else the host:port of REGISTRY_URL
        def host(env):
            cfg = S.Config(env)
            cfg.client = self.cfg.client
            return S.routes(cfg)[0]["/api/config"]({})
        self.assertEqual(host({"UI_REGISTRY_HOST": "docker.example.internal:5000"})["registryHost"], "docker.example.internal:5000")
        self.assertTrue(host({"UI_REGISTRY_HOST": "docker.example.internal:5000"})["registryHostSet"])
        fallback = host({"REGISTRY_URL": "https://registry.example:5443"})
        self.assertEqual((fallback["registryHost"], fallback["registryHostSet"]), ("registry.example:5443", False))
        # the version and revision baked into the image, with dev defaults for a plain checkout
        self.assertEqual((host({})["version"], host({})["revision"]), ("dev", "unknown"))
        built = host({"APP_VERSION": "1.2.3", "APP_REVISION": "abc1234def"})
        self.assertEqual((built["version"], built["revision"]), ("1.2.3", "abc1234def"))
        for bad in ("https://x:5000", "x/y", "x y", "x:5000/"):
            with self.assertRaises(ValueError):
                S.Config({"UI_REGISTRY_HOST": bad})
        # the registry storage, shown inside a command to copy: a path or a volume name, never shell syntax
        self.assertEqual(host({})["registryStorage"], "")
        for good in ("/data/registry", "/srv/registry-data/", "registry_data", "a1.b-c"):
            self.assertEqual(host({"UI_REGISTRY_STORAGE": good})["registryStorage"], good)
        for bad in ("/", "rel/path", "/a b", "/a;rm", "$(x)", "/a/../b", "-v", "a:ro", "/a:ro", "/" + "a" * 260, "a`b`"):
            with self.assertRaises(ValueError, msg=bad):
                S.Config({"UI_REGISTRY_STORAGE": bad})
        # the registry's compose service, shown in the garbage collection commands
        self.assertEqual(host({"UI_REGISTRY_SERVICE": "registry_2.a-b"})["registryService"], "registry_2.a-b")
        for bad in ("-x", "a b", "a;b", "$(x)", "a" * 64):
            with self.assertRaises(ValueError, msg=bad):
                S.Config({"UI_REGISTRY_SERVICE": bad})
        # the promote shortcuts: a default list, or the configured one, each a folder name
        self.assertEqual(host({})["environments"], ["dev", "test", "uat", "staging", "prod"])
        self.assertEqual(host({"UI_ENVIRONMENTS": " qa , prod "})["environments"], ["qa", "prod"])
        self.assertEqual(host({"UI_ENVIRONMENTS": "team-a/dev,team-a/prod,prod,prod"})["environments"], ["team-a/dev", "team-a/prod", "prod"])  # order kept, a prefix may have segments, repeats go
        for bad in ("Dev", "a//b", "/a", "a/", "x y", "dev,Prod", ",".join(f"e{i}" for i in range(13))):
            with self.assertRaises(ValueError, msg=bad):
                S.Config({"UI_ENVIRONMENTS": bad})

    def test_tagnames_groups_the_pollers_tags_by_repository(self):
        self.cfg.state.tags = {"a/app:v2": {}, "a/app:v1": {}, "b:latest": {}}
        self.cfg.state.empty = {"gone/repo"}
        self.assertEqual(self.get["/api/tagnames"]({}), {"repos": {"a/app": ["v1", "v2"], "b": ["latest"]}, "truncated": False, "empty": ["gone/repo"], "helm": []})
        S.MAX_TAGNAMES, cap = 2, S.MAX_TAGNAMES
        try:
            capped = self.get["/api/tagnames"]({})
        finally:
            S.MAX_TAGNAMES = cap
        self.assertEqual(capped, {"repos": {"a/app": ["v1", "v2"]}, "truncated": True, "empty": ["gone/repo"], "helm": []})

    def test_refs_names_every_tag_on_a_digest_in_every_repository(self):
        self.cfg.state.tags = {"a/app:v1": {"digest": D("1")}, "b/copy:prod": {"digest": D("1")}, "a/app:latest": {"digest": D("1")}, "a/app:v2": {"digest": D("2")}}
        self.assertEqual(self.get["/api/refs"]({"digest": [D("1")]}), {"refs": ["a/app:latest", "a/app:v1", "b/copy:prod"], "more": 0})
        self.assertEqual(self.get["/api/refs"]({"digest": [D("9")]}), {"refs": [], "more": 0})
        S.MAX_REFS, cap = 1, S.MAX_REFS
        try:
            self.assertEqual(self.get["/api/refs"]({"digest": [D("1")]}), {"refs": ["a/app:latest"], "more": 2})
        finally:
            S.MAX_REFS = cap
        with self.assertRaises(R.RegistryError):
            self.get["/api/refs"]({"digest": ["latest"]})

    def test_parents_names_the_tagged_indexes_that_list_a_digest(self):
        parents = self.get["/api/parents"]
        child = parents({"repo": ["a/app"], "digest": [D("b")]})
        self.assertEqual(child, {"parents": [{"tag": "latest", "platform": ""}, {"tag": "other", "platform": ""}], "more": 0, "children": 0, "removable": 0})
        self.assertEqual(parents({"repo": ["a/app"], "digest": [D("a")]}), {"parents": [], "more": 0, "children": 2, "removable": 2})  # a tagged index has no parent, two children
        self.cfg.client.tags = lambda repo: [f"t{i}" for i in range(7)]  # at most five are named, the rest are counted
        many = parents({"repo": ["a/app"], "digest": [D("b")]})
        self.assertEqual(([p["tag"] for p in many["parents"]], many["more"]), (["t0", "t1", "t2", "t3", "t4"], 2))
        for bad in ({"repo": ["a/app"], "digest": ["latest"]}, {"repo": ["A/app"], "digest": [D("b")]}, {"repo": ["a/app"]}):
            with self.assertRaises(R.RegistryError, msg=bad):
                parents(bad)

    def test_manifest_config_type_and_created_are_validated(self):
        def view(config_type, blob):
            class C(FakeClient):
                def manifest(self, repo, ref, head=False):
                    cfg = {"digest": D("1"), **({"mediaType": config_type} if config_type else {})}
                    return (('{"config":%s,"layers":[]}' % json.dumps(cfg)).encode(), IMG, D("a"))

                def call(self, method, path, headers=None, body=None, ok=(200,)):
                    return 200, {}, json.dumps(blob).encode()
            return S.view_manifest(C(), "a/app", "1.0", with_tags=False)
        chart = view("application/vnd.cncf.helm.config.v1+json", {"name": "demo", "version": "0.2.0"})
        self.assertEqual(chart["configType"], "application/vnd.cncf.helm.config.v1+json")
        self.assertNotIn("created", chart)  # a chart config has no build time
        self.assertNotIn("platform", chart)  # nor an os or architecture
        img = view("application/vnd.oci.image.config.v1+json", {"os": "linux", "architecture": "arm64", "created": "2025-03-01T10:20:30.123456789Z"})
        self.assertEqual((img["created"], img["platform"]["os"]), ("2025-03-01T10:20:30.123456789Z", "linux"))
        self.assertEqual(view("", {"created": "2025-03-01T10:20:30+11:00"})["created"], "2025-03-01T10:20:30+11:00")
        self.assertNotIn("configType", view("", {}))
        for bad in ("text/html; x=y", "NOTVALID", "a b/c", "x/" + "y" * 200, "image/<script>"):
            self.assertNotIn("configType", view(bad, {}), bad)
        for bad in ("yesterday", "2025-03-01", "2025-03-01T10:20:30", "<b>2025-03-01T10:20:30Z</b>", 20250301):
            self.assertNotIn("created", view("", {"created": bad}), bad)

    def test_manifest_without_tags_makes_no_tag_listing(self):
        listed = []
        self.cfg.client.tags = lambda repo: listed.append(repo) or ["latest"]
        plain = self.get["/api/manifest"]({"repo": ["a/app"], "ref": ["latest"], "tags": ["0"]})
        self.assertEqual((listed, "tags" in plain), ([], False))
        full = self.get["/api/manifest"]({"repo": ["a/app"], "ref": ["latest"]})
        self.assertEqual((listed, "tags" in full), (["a/app"], True))  # the default form still lists, for delete and move

    def test_manifest_views(self):
        idx = self.get["/api/manifest"]({"repo": ["a/app"], "ref": ["latest"]})
        self.assertTrue(idx["index"])
        self.assertEqual(len(idx["platforms"]), 2)
        img = S.view_manifest(self.cfg.client, "a/app", D("b"))
        self.assertEqual((img["platform"], len(img["layers"])), ({"os": "linux", "architecture": "arm64"}, 1))

    def test_children_must_be_a_json_boolean(self):
        out = self.post["/api/delete"]({"repo": "a/app", "digest": D("a"), "children": "false"})
        self.assertEqual(out["deleted"], [D("a")])  # the string "false" is not true

    def test_writes_wake_the_poller(self):
        woken = []
        self.cfg.poller = type("Poller", (), {"wake": lambda self: woken.append(1)})()
        body = {"src": "a/app", "srcRef": "latest", "dst": "c/app", "dstRef": "v1"}
        self.assertEqual(self.post["/api/copy"](body)["digest"], D("a"))
        self.assertIn("deleted", self.post["/api/delete"]({"repo": "a/app", "digest": D("a")}))
        self.assertEqual(len(woken), 2)
        with self.assertRaises(KeyError):
            self.post["/api/copy"]({"src": "a/app"})


class DeleteTags(unittest.TestCase):
    """Several tags in one call: each digest goes through delete() once, with all its checks."""
    def client(self, tags=None, tag_delete=False):
        class C(FakeClient):
            """A registry that forgets what is deleted. 1.36 and latest share the index a; certcheck is its child b; solo is d.
            A digest DELETE drops every tag on it. tag_delete: a tag DELETE removes that tag (registry:3), else it is 400 (registry:2)."""
            def __init__(self):
                super().__init__()
                self.m[D("d")] = (self.m[D("b")][0].replace(b"}]}", b"},{}]}"), IMG, D("d"))  # its own bytes, so a PUT finds its digest
                self.refs, self.gone = dict(tags or {"1.36": D("a"), "latest": D("a"), "certcheck": D("b"), "solo": D("d")}), set()
            delete_enabled = lambda self: True  # noqa: E731
            tags = lambda self, repo: [t for t, d in self.refs.items() if d not in self.gone]  # noqa: E731

            def manifest(self, repo, ref, head=False):
                digest = self.refs.get(ref, ref)
                if digest in self.gone or digest not in self.m:
                    raise R.RegistryError(404, "registry said 404 MANIFEST_UNKNOWN: manifest unknown")
                return self.m[digest]

            def call(self, method, path, headers=None, body=None, ok=(200,)):
                super().call(method, path)
                ref = path.rsplit("/", 1)[1]
                if method == "DELETE" and ref not in self.m:
                    if not tag_delete:
                        raise R.RegistryError(400, "registry said 400 DIGEST_INVALID")
                    self.refs.pop(ref)
                elif method == "DELETE":
                    self.gone.add(ref)
                    self.refs = {t: d for t, d in self.refs.items() if d != ref}
                elif method == "PUT":
                    d = next(k for k, v in self.m.items() if v[0] == body)
                    self.refs[ref], _ = d, self.gone.discard(d)
                return 202, {}, b""
        return C()

    def test_an_unselected_tag_on_the_digest_stays_registry_3(self):
        c = self.client(tag_delete=True)
        out = R.delete_tags(c, "test/busybox", ["latest"])
        self.assertEqual((out[0]["status"], out[0]["deleted"]), ("deleted", []))
        self.assertEqual([p for m, p in c.calls if m in ("DELETE", "PUT")], ["/v2/test/busybox/manifests/latest"])
        self.assertEqual(c.refs["1.36"], D("a"))
        self.assertNotIn("latest", c.refs)

    def test_an_unselected_tag_on_the_digest_is_put_back_registry_2(self):
        c = self.client()
        out = R.delete_tags(c, "test/busybox", ["latest"], with_children=True)
        self.assertEqual((out[0]["status"], out[0]["deleted"]), ("deleted", []))
        self.assertEqual([(m, p.rsplit("/", 1)[1]) for m, p in c.calls if m in ("DELETE", "PUT")],
                         [("DELETE", "latest"), ("DELETE", D("a")), ("PUT", "1.36")])  # no child goes: 1.36 still uses them
        self.assertEqual((c.tags("test/busybox"), c.refs.get("latest")), (["certcheck", "solo", "1.36"], None))

    def test_a_tag_delete_that_stops_part_way_names_what_went(self):
        c = self.client({"a": D("d"), "b": D("d"), "c": D("d")}, tag_delete=True)
        real = c.call

        def second_fails(method, path, headers=None, body=None, ok=(200,)):
            if path.endswith("/b"):
                raise R.RegistryError(500, "registry said 500")
            return real(method, path, headers, body, ok)
        c.call = second_fails
        out = R.delete_tags(c, "test/busybox", ["a", "b"])
        self.assertEqual((out[0]["status"], out[0]["error"]), ("failed", "a removed, b not (registry said 500)"))
        self.assertEqual(sorted(c.refs), ["b", "c"])

    def test_a_kept_tag_that_cannot_be_put_back_is_named(self):
        c = self.client({"a": D("d"), "b": D("d"), "c": D("d")})
        put = c.call

        def failing(method, path, headers=None, body=None, ok=(200,)):
            if method == "PUT":
                raise R.RegistryError(500, "registry said 500")
            return put(method, path, headers, body, ok)
        c.call = failing
        out = R.delete_tags(c, "test/busybox", ["a"])
        self.assertEqual(out[0]["status"], "failed")
        self.assertIn("b, c could not be put back", out[0]["error"])

    def test_tags_on_one_digest_are_one_delete(self):
        c = self.client()
        out = R.delete_tags(c, "test/busybox", ["1.36", "latest"])
        self.assertEqual([(r["tag"], r["status"]) for r in out], [("1.36", "deleted"), ("latest", "deleted")])
        self.assertEqual((out[0]["deleted"], out[1]["with"]), ([D("a")], "1.36"))  # the second tag is not an error
        self.assertEqual([p for m, p in c.calls if m == "DELETE"], [f"/v2/test/busybox/manifests/{D('a')}"])

    def test_partial_failure_and_a_missing_tag(self):
        c = self.client()
        out = R.delete_tags(c, "test/busybox", ["certcheck", "solo", "nope"])
        by = {r["tag"]: r for r in out}
        self.assertEqual([r["tag"] for r in out], ["certcheck", "solo", "nope"])  # in the order asked
        self.assertEqual(by["certcheck"]["status"], "failed")  # a child of the tagged index 1.36: refused as a single delete is
        self.assertIn("1.36", by["certcheck"]["error"])
        self.assertEqual((by["solo"]["status"], by["solo"]["deleted"]), ("deleted", [D("d")]))
        self.assertEqual((by["nope"]["status"], by["nope"]["error"]), ("skipped", "tag not found"))
        self.assertNotIn(D("b"), c.gone)

    def test_an_index_goes_before_its_selected_child(self):
        c = self.client()
        out = R.delete_tags(c, "test/busybox", ["certcheck", "1.36", "latest"])
        self.assertEqual([r["status"] for r in out], ["deleted", "deleted", "deleted"])
        self.assertEqual([p.rsplit("/", 1)[1] for m, p in c.calls if m == "DELETE"], [D("a"), D("b")])

    def test_shared_digest_shares_a_failure(self):
        c = self.client({"a": D("b"), "b": D("b"), "idx": D("a")})
        out = R.delete_tags(c, "test/busybox", ["a", "b"])
        self.assertEqual([r["status"] for r in out], ["failed", "failed"])
        self.assertEqual(out[0]["error"], out[1]["error"])
        self.assertFalse([m for m, _ in c.calls if m == "DELETE"])

    def test_children_are_passed_on(self):
        c = self.client({"1.36": D("a")})
        self.assertEqual(R.delete_tags(c, "test/busybox", ["1.36"], with_children=True)[0]["deleted"], [D("a"), D("b"), D("c")])

    def test_batch_limit_and_names(self):
        c = self.client()
        for bad in ([], ["x"] * (R.MAX_BATCH + 1), "latest", [1], ["a/b"], [D("a")], ["-x"]):
            with self.assertRaises(R.RegistryError, msg=bad) as e:
                R.delete_tags(c, "test/busybox", bad)
            self.assertEqual(e.exception.status, 400)
        self.assertEqual(c.calls, [])  # refused before any registry call
        with self.assertRaises(R.RegistryError):
            R.delete_tags(c, "Bad/Repo", ["latest"])
        self.assertEqual(len(R.delete_tags(c, "test/busybox", ["solo"] * R.MAX_BATCH)), 1)  # a repeated tag is one item

    def test_deletion_disabled_refuses_the_whole_batch(self):
        c = self.client()
        c.delete_enabled = lambda: False
        with self.assertRaises(R.RegistryError) as e:
            R.delete_tags(c, "test/busybox", ["solo"])
        self.assertEqual(e.exception.status, 405)
        self.assertEqual(c.calls, [])

    def test_route_wakes_the_poller_once(self):
        cfg = S.Config({})
        cfg.client = self.client()
        woken = []
        cfg.poller = type("Poller", (), {"wake": lambda self: woken.append(1)})()
        get, post = S.routes(cfg)
        self.assertEqual(get["/api/config"]({})["maxBatch"], R.MAX_BATCH)  # the UI caps a selection at the same number
        out = post["/api/delete-tags"]({"repo": "test/busybox", "tags": ["solo", "1.36", "latest"], "children": "true"})
        self.assertEqual([r["status"] for r in out["results"]], ["deleted", "deleted", "deleted"])
        self.assertEqual(out["results"][1]["deleted"], [D("a")])  # the string "true" is not true
        self.assertEqual(woken, [1])

    def test_guards_are_the_same_as_single_delete(self):
        def serve(env):
            cfg = S.Config(env)
            cfg.client = self.client()
            srv = S.BoundedServer(("127.0.0.1", 0), S.make_handler(cfg), 8)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            return cfg, srv.server_address[1]

        def post(port, body, token, extra="", length=None):
            c = socket.create_connection(("127.0.0.1", port), timeout=5)
            self.addCleanup(c.close)
            c.sendall((f"POST /api/delete-tags HTTP/1.0\r\nHost: t\r\nContent-Type: application/json\r\nX-CSRF-Token: {token}\r\n"
                       f"Content-Length: {length or len(body)}\r\n{extra}\r\n").encode() + body)
            out = b""
            while chunk := c.recv(4096):
                out += chunk
            head, _, rest = out.partition(b"\r\n\r\n")
            return int(head.split(b" ")[1]), json.loads(rest)
        body = json.dumps({"repo": "test/busybox", "tags": ["solo"]}).encode()
        cfg, port = serve({"UI_READONLY": "true"})
        self.assertEqual(post(port, body, cfg.csrf)[0], 403)
        self.assertNotIn(D("d"), cfg.client.gone)
        cfg, port = serve({"UI_LOGIN_URL": "/oauth2/start"})
        self.assertEqual(post(port, body, cfg.csrf)[0], 401)  # anonymous behind the auth proxy
        self.assertEqual(post(port, body, "wrong", "X-Forwarded-Email: a@example.internal\r\n")[0], 403)
        self.assertNotIn(D("d"), cfg.client.gone)
        status, out = post(port, body, cfg.csrf, "X-Forwarded-Email: a@example.internal\r\n")
        self.assertEqual((status, out["results"][0]["status"]), (200, "deleted"))
        cfg, port = serve({})
        full = json.dumps({"repo": "test/busybox", "tags": [f"t{i:03d}" + "x" * 124 for i in range(R.MAX_BATCH)]}).encode()
        self.assertGreater(len(full), S.MAX_BODY)  # a full batch of long names fits the larger limit of this route only
        self.assertEqual(post(port, full, cfg.csrf)[0], 200)
        self.assertEqual(post(port, b"{}", cfg.csrf, length=S.MAX_BATCH_BODY + 1)[0], 413)  # refused from the header, before the body is read


class Countdown(unittest.TestCase):
    def test_stream_says_when_the_next_walk_is(self):
        cfg = S.Config({})
        cfg.poller = type("P", (), {"next_poll": (time.time() + 5, 5), "checked": time.time() - 2, "healthy": lambda self: True, "forget": lambda self, v: None})()
        srv = S.BoundedServer(("127.0.0.1", 0), S.make_handler(cfg), 8)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        c = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5)
        self.addCleanup(c.close)
        c.sendall(b"GET /api/events HTTP/1.0\r\nHost: t\r\n\r\n")
        out = b""
        while b"event: poll" not in out or not out.endswith(b"\n\n"):
            out += c.recv(4096)
        poll = json.loads(out.split(b"event: poll\ndata: ")[1].split(b"\n")[0])
        self.assertEqual(poll["wait"], 5)
        self.assertTrue(3 < poll["left"] <= 5)
        self.assertTrue(2 <= poll["checkedAgo"] < 4)  # the footer's "checked" time moves with every walk
        self.assertTrue(2 <= S.routes(cfg)[0]["/api/recent"]({})["checkedAgo"] < 4)


class RefreshInterval(unittest.TestCase):
    def test_viewers_shorten_the_walk_down_to_the_floor(self):
        p = P.Poller(FakeRegistry({}), P.State(clock=Clock()), interval=30, minimum=10)
        p.want("a", 5)  # below the floor: clamped
        self.assertEqual(p.wait_for(0), 10)
        self.assertTrue(p.kick.is_set())  # a shorter interval takes effect now, not after the old wait
        p.want("b", 15)
        self.assertEqual(p.wait_for(0), 10)  # the shortest wins
        p.forget("a")  # its stream closed
        self.assertEqual(p.wait_for(0), 15)
        p.want("c", 60)
        self.assertEqual(p.period(), 15)  # never slower than UI_POLL_INTERVAL
        with unittest.mock.patch("poller.time.monotonic", return_value=time.monotonic() + 31):
            self.assertEqual(p.wait_for(0), 30)  # b not renewed within two of its intervals: back to the default
        self.assertEqual(S.Config({"UI_POLL_MIN": "3"}).poll_min, 10)
        self.assertEqual(S.Config({"UI_POLL_MIN": "20"}).poll_min, 20)


class Stream(unittest.TestCase):
    def test_refused_mount_streams_the_blob(self):
        calls = []

        class Body:
            status, headers = 200, {"Content-Length": "3"}
            __enter__ = lambda self: self  # noqa: E731
            __exit__ = lambda self, *a: None  # noqa: E731

        class C:
            def call(self, method, path, headers=None, body=None, ok=(200,)):
                calls.append((method, path))
                return (202, {"Location": "http://other.example/v2/d/app/blobs/uploads/u1?_state=x"}, b"") if "mount" in path else (ok[0], {"Location": "/v2/d/app/blobs/uploads/u2"}, b"")

            def open(self, method, path, headers=None, body=None, timeout=30):
                calls.append((method, path))
                return Body()
        R.copy_blob(C(), "s/app", "d/app", D("1"))
        self.assertEqual([m for m, _ in calls], ["POST", "DELETE", "POST", "GET", "PUT"])
        self.assertEqual(calls[1][1], "/v2/d/app/blobs/uploads/u1?_state=x")  # the host of Location is dropped
        self.assertTrue(calls[-1][1].endswith(f"u2?digest={D('1')}"))

    def test_move_verifies_then_deletes_the_source(self):
        class C(FakeClient):
            delete_enabled = lambda self: True  # noqa: E731
            tags = lambda self, repo: []  # noqa: E731
        c = C()
        self.assertEqual(R.move(c, "s/app", "latest", "d/app", "latest"), [D("a"), D("b"), D("c")])
        self.assertEqual([p for m, p in c.calls if m == "DELETE"][0], f"/v2/s/app/manifests/{D('a')}")


class Storage(unittest.TestCase):
    """Layer push times and tag history, read from a registry:2 filesystem storage tree mounted read-only."""
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        v2 = os.path.join(self.root, R.STORAGE)

        def touch(path, when):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
            os.utime(path, (when, when))
        touch(os.path.join(v2, "blobs/sha256", "22", "2" * 64, "data"), 1000)  # the layer of D("b"), pushed long ago
        tags = os.path.join(v2, "repositories/a/app/_manifests/tags/latest/index/sha256")
        revisions = os.path.join(v2, "repositories/a/app/_manifests/revisions/sha256")
        touch(os.path.join(tags, "b" * 64, "link"), 3000)  # latest now, rebuilt under the same tag
        touch(os.path.join(tags, "c" * 64, "link"), 2000)  # what latest pointed at before
        touch(os.path.join(tags, "not-a-digest", "link"), 4000)
        touch(os.path.join(revisions, "b" * 64, "link"), 3000)  # D("c") was deleted: in the history, not pullable

    def test_blob_pushed(self):
        self.assertEqual(R.blob_pushed(self.root, D("2")), 1000)
        self.assertIsNone(R.blob_pushed(self.root, D("9")))  # not in storage
        self.assertIsNone(R.blob_pushed(None, D("2")))  # storage not mounted
        self.assertIsNone(R.blob_pushed(self.root, "sha256:../../etc"))

    def test_storage_probe(self):
        lines = R.storage_probe(self.root)
        self.assertEqual(len(lines), 5)
        self.assertIn("tag link", lines[-1])
        self.assertIn(": readable, tag history", lines[-1])
        lines = R.storage_probe(os.path.join(self.root, R.STORAGE))  # mounted one level too deep
        self.assertIn("NOT READABLE", lines[1])
        self.assertIn("not docker/registry/v2", lines[2])

    def test_perm_hint_names_the_uid_and_fix(self):
        import errno
        hint = R.perm_hint(OSError(errno.EACCES, "Permission denied"))
        self.assertIn("errno 13", hint)
        self.assertIn(str(os.getuid()), hint)  # the UID to chown to
        self.assertIn("chown", hint)
        self.assertIsNone(R.perm_hint(OSError(errno.ENOENT, "No such file")))  # only permission errors get the hint

    @unittest.skipIf(os.getuid() == 0, "root bypasses the permission bits")
    def test_storage_probe_reports_errno_13(self):
        deep = os.path.join(self.root, R.STORAGE, "repositories")
        mode = os.stat(deep).st_mode
        os.chmod(deep, 0)
        try:
            lines = R.storage_probe(self.root)
        finally:
            os.chmod(deep, mode)
        self.assertTrue(any("errno 13" in line for line in lines), lines)

    def test_tag_history_newest_first(self):
        self.assertEqual(R.tag_history(self.root, "a/app", "latest"), [
            {"digest": D("b"), "time": 3000, "present": True}, {"digest": D("c"), "time": 2000, "present": False}])
        self.assertEqual(R.tag_history(self.root, "a/app", "missing"), [])
        self.assertEqual(R.tag_history(None, "a/app", "latest"), [])
        self.assertEqual(R.tag_history(self.root, "a/app", ".."), [])
        with self.assertRaises(R.RegistryError):
            R.tag_history(self.root, "../a", "latest")

    def test_manifest_route(self):
        cfg = S.Config({"UI_REGISTRY_STORAGE_MOUNT": self.root})
        cfg.client = FakeClient()
        cfg.client.call = lambda *a, **k: (200, {}, b"{}")
        cfg.client.delete_enabled = lambda: True
        get = S.routes(cfg)[0]
        m = get["/api/manifest"]({"repo": ["a/app"], "ref": [D("b")], "tags": ["0"]})
        self.assertEqual(m["layers"], [{"digest": D("2"), "size": None, "pushed": 1000, "used": [1000, "mtime"]}])
        self.assertEqual(len(get["/api/history"]({"repo": ["a/app"], "tag": ["latest"]})), 2)
        self.assertTrue(get["/api/config"]({})["storageMount"])

    def test_without_storage(self):
        cfg = S.Config({"UI_REGISTRY_STORAGE_MOUNT": os.path.join(self.root, "absent")})
        self.assertIsNone(cfg.storage_mount)  # a missing mount turns the feature off, the UI still starts
        cfg.client = FakeClient()
        cfg.client.call = lambda *a, **k: (200, {}, b"{}")
        get = S.routes(cfg)[0]
        self.assertNotIn("pushed", get["/api/manifest"]({"repo": ["a/app"], "ref": [D("b")], "tags": ["0"]})["layers"][0])
        self.assertEqual(get["/api/history"]({"repo": ["a/app"], "tag": ["latest"]}), [])


class UsageAges(unittest.TestCase):
    def test_atime_wins_only_when_newer_than_mtime(self):
        self.assertEqual(U.pick_age(5000, 3000, 1000), (5000, "atime"))
        self.assertEqual(U.pick_age(3000, 3000, 1000), (3000, "mtime"))  # relatime never read it, or noatime froze it
        self.assertEqual(U.pick_age(2000, 3000), (3000, "mtime"))
        self.assertEqual(U.pick_age(0, 0, 1000), (1000, "created"))
        self.assertEqual(U.pick_age(0, 3000, 1000), (3000, "mtime"))  # a birth time is the last resort
        self.assertEqual(U.pick_age(5000, 0), (5000, "atime"))
        self.assertIsNone(U.pick_age(0, 0))

    def test_newest_of_two_and_none(self):
        self.assertEqual(U.newest((5, "mtime"), (9, "atime")), (9, "atime"))
        self.assertEqual(U.newest((9, "mtime"), (9, "atime")), (9, "atime"))  # a tie keeps the better source
        self.assertEqual(U.newest(None, (1, "mtime")), (1, "mtime"))
        self.assertIsNone(U.newest(None, None))

    def test_blob_age_reads_the_file_times(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        path = U.blob_path(root, D("2"))
        os.makedirs(os.path.dirname(path))
        open(path, "w").write("x")
        os.utime(path, (9000, 3000))
        self.assertEqual(U.blob_age(root, D("2")), [9000, "atime"])
        os.utime(path, (3000, 3000))
        self.assertEqual(U.blob_age(root, D("2")), [3000, "mtime"])
        self.assertIsNone(U.blob_age(root, D("9")))
        self.assertIsNone(U.blob_age(None, D("2")))
        self.assertIsNone(U.blob_age(root, "sha256:../../x"))
        self.assertEqual(U.disk_total(root), (1, 1, 1))
        self.assertEqual(U.disk_total(root, {D("2")}), (1, 1, 0))


def blobs(**kw):
    return {D(k): v for k, v in kw.items()}


class UsageMap(unittest.TestCase):
    TAGS = {"a/x:1": D("1"), "a/x:latest": D("1"), "a/y:1": D("2"), "b:1": D("3")}
    # blob s is used by every digest, p only by the two digests in namespace a
    BLOBS = {D("1"): blobs(m1=10, s=50, p=20, own1=100), D("2"): blobs(m2=10, s=50, p=20, own2=7), D("3"): blobs(m3=10, s=50, own3=1)}

    def run_map(self, ages=None):
        return U.analyse(self.TAGS, self.BLOBS, ages)

    def test_every_node_is_the_sum_of_its_kids(self):
        def check(n):
            if n["kids"]:
                self.assertEqual(n["size"], sum(k["size"] for k in n["kids"]), n["name"])
                for k in n["kids"]:
                    check(k)
        check(self.run_map()["tree"])

    def test_repository_bytes_count_shared_layers_in_each_repository(self):
        self.assertEqual(self.run_map()["repos"], {"a/x": 180, "a/y": 87, "b": 61})

    def test_age_is_the_newest_blob_and_marks_stale_nodes(self):
        ages = {D("own1"): (900, "atime"), D("own2"): (100, "mtime"), D("s"): (500, "mtime"), D("p"): (100, "mtime")}
        r = self.run_map(ages)
        self.assertEqual(r["ages"]["a/x"], {"1": [900, "atime"], "latest": [900, "atime"]})
        self.assertEqual(r["ages"]["a/y"], {"1": [100, "mtime"]})  # its own layer, not the base layer other images pull
        self.assertEqual(r["ages"]["b"], {"1": [500, "mtime"]})  # no layer of its own with an age: all its layers
        self.assertEqual(r["tree"]["used"], [900, "atime"])
        self.assertEqual(self.run_map()["ages"], {})  # no storage, no ages
        self.assertIsNone(self.run_map()["tree"]["used"])

    def test_manifest_blobs_and_children_are_followed(self):
        index = ('{"manifests":[{"digest":"%s"},{"digest":"nope"}]}' % D("b")).encode()
        image = ('{"config":{"digest":"%s","size":3},"layers":[{"digest":"%s","size":9},{"digest":"%s"},"x"]}' % (D("1"), D("2"), D("3"))).encode()
        store = {D("a"): index, D("b"): image}

        def read(d):
            if d not in store:
                raise R.RegistryError(404, "gone")
            return store[d]
        got, layers = U.blobs_of(read, D("a"))
        self.assertEqual(got, {D("a"): len(index), D("b"): len(image), D("1"): 3, D("2"): 9, D("3"): 0})
        self.assertEqual(layers, {D("2"), D("3")})  # the config and the manifests are not layers
        self.assertEqual(U.blobs_of(read, D("c")), ({}, set()))  # unreadable counts as nothing
        self.assertEqual(U.blobs_of(lambda d: b"[1]", D("a")), ({}, set()))


class StorageView(unittest.TestCase):
    TAGS = UsageMap.TAGS
    BLOBS = UsageMap.BLOBS
    AGES = {D("own1"): (900, "atime"), D("own2"): (100, "mtime"), D("s"): (500, "mtime"), D("p"): (100, "mtime"), D("own3"): (300, "mtime")}

    def test_garbage_collection_frees_blobs_whose_every_holder_is_selected(self):
        r = U.analyse(self.TAGS, self.BLOBS, self.AGES)
        leaf = ("a/x", D("1"))
        everything = {k: self.BLOBS[k[1]] for k in r["leaves"]}
        self.assertEqual(U.freed([leaf], r["holders"], r["sizes"], everything), 110)  # s and p are still used elsewhere
        both = [leaf, ("a/y", D("2"))]
        self.assertEqual(U.freed(both, r["holders"], r["sizes"], everything), 110 + 17 + 20)  # p goes when both of its holders do
        self.assertEqual(U.freed(list(r["leaves"]), r["holders"], r["sizes"], everything), r["total"])

    def test_stale_summary_counts_tags_and_what_goes_with_them(self):
        r = U.analyse(self.TAGS, self.BLOBS, self.AGES)
        by = {d: b for d, b in self.BLOBS.items()}
        out = U.stale_summary(r, by, 200 + 180 * U.DAY, days=180)  # only a/y (last used at 100) is older than 180 days; p is still used by a/x
        self.assertEqual(out, {"tags": 1, "frees": 17})
        self.assertEqual(U.stale_summary(U.analyse(self.TAGS, self.BLOBS), by, 5), None)  # no ages

    def test_repo_detail_gives_what_a_selection_frees_and_marks_tags_that_share_a_digest(self):
        r = U.analyse(self.TAGS, self.BLOBS, self.AGES)
        d = U.repo_detail(r, self.BLOBS, "a/x", {"1": 77})
        rows = {t["tag"]: t for t in d["tags"]}
        self.assertEqual((rows["1"]["frees"], rows["latest"]["frees"], rows["latest"]["shares"]), (110, 0, "1"))
        self.assertEqual((rows["1"]["size"], rows["1"]["pushed"], rows["1"]["used"]), (180, 77, [900, "atime"]))
        held = {tuple(b) for b in d["blobs"]}
        self.assertIn((50, 3), held)  # s: three leaves use it
        self.assertEqual(sum(b[0] for b in d["blobs"]), 180)
        self.assertEqual(rows["latest"]["blobs"], [])
        self.assertEqual(U.repo_detail(r, self.BLOBS, "nope"), {"blobs": [], "tags": []})

    def test_fs_usage_and_the_atime_flag(self):
        fs = U.fs_usage(tempfile.gettempdir())
        self.assertTrue(fs["total"] >= fs["used"] > 0)
        self.assertIsNone(U.fs_usage("/no/such/dir"))
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        image = ('{"config":{"digest":"%s","size":3},"layers":[{"digest":"%s","size":40}]}' % (D("1"), D("2"))).encode()
        digest = R.hashed(image, "sha256:")
        for dg, body, when in ((digest, image, (1, 1)), (D("1"), b"abc", (1, 1)), (D("2"), b"x" * 40, (800, 100))):
            path = U.blob_path(root, dg)
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as f:
                f.write(body)
            os.utime(path, when)
        st = P.State(clock=Clock())
        st.update({"a"}, {"a:1": digest})
        st.mark_baselined()
        self.assertTrue(U.Usage(object(), st, root, clock=Clock()).scan()["atime"])
        os.utime(U.blob_path(root, D("2")), (100, 100))  # access time frozen at the push, as under noatime
        out = U.Usage(object(), st, root, clock=Clock()).scan()
        self.assertFalse(out["atime"])  # decided per scan
        self.assertEqual(out["ages"]["a"]["1"], [100, "mtime"])


def blobs_(**kw):
    return {D(k): v for k, v in kw.items()}


class UsageHistory(unittest.TestCase):
    def pts(self, *times):
        return [{"t": t, "total": i, "disk": None, "repos": {}} for i, t in enumerate(times)]

    def test_thin_keeps_hourly_for_a_week_then_one_per_day(self):
        now = 100 * U.DAY
        week = [now - h * U.HOUR for h in range(0, 24 * 7, 1)]  # 168 hourly points inside the week
        old = [now - 10 * U.DAY + h * U.HOUR for h in range(24)] + [now - 20 * U.DAY + h * U.HOUR for h in range(24)]
        out = U.thin(self.pts(*week, *old), now)
        self.assertEqual(len([p for p in out if now - p["t"] <= 7 * U.DAY]), 168)
        older = [p for p in out if now - p["t"] > 7 * U.DAY]
        self.assertEqual(len(older), 2)  # one for each of the two days
        self.assertEqual(sorted(p["t"] for p in older), [now - 20 * U.DAY + 23 * U.HOUR, now - 10 * U.DAY + 23 * U.HOUR])  # the last of its day
        self.assertEqual(out, sorted(out, key=lambda p: p["t"]))
        self.assertEqual(U.thin(out, now), out)  # thinning twice changes nothing

    def test_thin_drops_what_is_past_the_keep_window(self):
        now = 200 * U.DAY
        out = U.thin(self.pts(now - 91 * U.DAY, now - 89 * U.DAY, now - 1), now)
        self.assertEqual(len(out), 2)

    def test_history_point_keeps_the_largest_repositories(self):
        repos = {f"r{i}": i for i in range(50)}
        p = U.history_point(12.7, 99, None, repos)
        self.assertEqual((p["t"], p["total"], len(p["repos"])), (12, 99, U.TOP_REPOS))
        self.assertIn("r49", p["repos"])
        self.assertNotIn("r0", p["repos"])

    def test_state_keeps_and_saves_the_history(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        clk = Clock()
        s = P.State(path, clock=clk)
        s.add_usage(U.history_point(clk.now, 5, 7, {"a": 5}), clk.now)
        s.save(force=True)
        t = P.State(path, clock=Clock())
        self.assertEqual(t.usage_history(), [{"t": 1000, "total": 5, "disk": 7, "repos": {"a": 5}}])
        self.assertEqual(P.State(clock=Clock()).usage_history(), [])

    def test_an_old_state_file_without_history_and_a_bad_history_still_load(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        s = P.State(path, clock=Clock())
        s.update({"a"}, {"a:1": "d1"})
        s.mark_baselined()
        s.save(force=True)
        doc = json.load(open(path))
        doc.pop("usage")
        json.dump(doc, open(path, "w"))
        self.assertEqual(P.State(path, clock=Clock()).tags, {"a:1": {"digest": "d1", "first": 1000.0, "changed": 0}})  # found before the baseline: push time unknown
        doc["usage"] = [{"t": 1, "total": 2, "repos": {}}, "junk", {"t": "x"}]
        json.dump(doc, open(path, "w"))
        self.assertEqual(len(P.State(path, clock=Clock()).usage_history()), 1)
        doc["usage"] = "junk"
        json.dump(doc, open(path, "w"))
        self.assertEqual(P.State(path, clock=Clock()).tags, {})  # a wrong shape is the same as any unreadable file


class UsageScan(unittest.TestCase):
    def test_scan_reads_manifests_from_the_storage_and_records_a_point(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        image = ('{"config":{"digest":"%s","size":3},"layers":[{"digest":"%s","size":40}]}' % (D("1"), D("2"))).encode()
        digest = R.hashed(image, "sha256:")
        for dg, body, when in ((digest, image, (9999, 100)), (D("1"), b"abc", (9999, 50)), (D("2"), b"x" * 40, (800, 100))):
            path = U.blob_path(root, dg)
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as f:
                f.write(body)
            os.utime(path, when)
        clk = Clock()
        st = P.State(clock=clk)
        st.update({"a/x"}, {"a/x:1": digest})
        st.mark_baselined()
        u = U.Usage(object(), st, root, clock=clk)  # no client: every manifest comes from the storage
        out = u.scan()
        self.assertEqual((out["total"], out["disk"], out["files"], out["blobs"]), (len(image) + 43, len(image) + 43, 3, 3))
        self.assertEqual(out["ages"], {"a/x": {"1": [800, "atime"]}})  # the read of the manifest and config (9999) does not count
        (point,) = st.usage_history()
        self.assertEqual((point["total"], point["repos"]), (len(image) + 43, {"a/x": len(image) + 43}))
        self.assertIs(u.snapshot(), out)

    def test_garbage_collection_figures_follow_every_manifest_the_storage_holds(self):
        """Garbage collection (no --delete-untagged) keeps the blobs of every manifest revision, tagged or not, and deletes the rest."""
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        img = lambda layer, n: ('{"config":{"digest":"%s","size":3},"layers":[{"digest":"%s","size":%d}]}' % (D("c"), layer, n)).encode()  # noqa: E731
        tagged, untagged, deleted = img(D("1"), 10), img(D("2"), 20), img(D("3"), 30)
        blobs = {R.hashed(b, "sha256:"): b for b in (tagged, untagged, deleted)}
        blobs.update({D("c"): b"abc", D("1"): b"x" * 10, D("2"): b"x" * 20, D("3"): b"x" * 30, D("4"): b"x" * 40})  # 4: no manifest uses it
        for dg, body in blobs.items():
            path = U.blob_path(root, dg)
            os.makedirs(os.path.dirname(path))
            with open(path, "wb") as f:
                f.write(body)
        rev = os.path.join(root, R.STORAGE, "repositories", "a", "x", "_manifests", "revisions", "sha256")
        for body, link in ((tagged, True), (untagged, True), (deleted, False)):  # a delete over the API removes the link file only
            d = os.path.join(rev, R.hashed(body, "sha256:").split(":")[1])
            os.makedirs(d)
            if link:
                open(os.path.join(d, "link"), "w").write(R.hashed(body, "sha256:"))
                os.utime(os.path.join(d, "link"), (5000, 5000))
        self.assertEqual(U.revisions(root), ({"a/x": {R.hashed(tagged, "sha256:"): 5000, R.hashed(untagged, "sha256:"): 5000}}, {}))
        now = os.path.join(root, R.STORAGE, "repositories", "a", "x", "_manifests", "tags", "new", "current")
        os.makedirs(now)
        open(os.path.join(now, "link"), "w").write(R.hashed(untagged, "sha256:"))  # a tag the poller has not seen yet
        self.assertEqual(U.revisions(root)[1], {"a/x": {R.hashed(untagged, "sha256:")}})
        shutil.rmtree(os.path.dirname(now))
        st = P.State(clock=Clock())
        st.update({"a/x"}, {"a/x:1": R.hashed(tagged, "sha256:")})
        st.mark_baselined()
        out = U.Usage(object(), st, root, clock=Clock()).scan()
        self.assertEqual(out["gcFrees"], len(deleted) + 30 + 40)  # the deleted manifest, its own layer and the loose blob
        self.assertEqual(out["untagged"], len(untagged) + 20)  # the config is shared with the tagged image, so it is not counted
        self.assertEqual((out["total"], out["tags"]), (len(tagged) + 13, 1))  # the tag figures are unchanged by untagged manifests
        self.assertEqual(out["untagged_rows"], {"a/x": [{"digest": R.hashed(untagged, "sha256:"), "size": len(untagged) + 23, "frees": len(untagged) + 20, "pushed": 5000, "index": False}]})

    def test_untagged_rows_leave_out_tagged_images_and_the_platforms_of_an_index(self):
        revs = {"a": {D("t"): 1, D("u"): 2, D("i"): 3, D("k"): 4}, "b": {D("o"): 5}}
        blobs = {D("t"): {D("t"): 1, D("s"): 100}, D("u"): {D("u"): 1, D("s"): 100, D("x"): 10},  # u shares s with the tagged image
                 D("i"): {D("i"): 1, D("k"): 1, D("y"): 20}, D("k"): {D("k"): 1, D("y"): 20},  # i is an untagged index, k its platform
                 D("o"): {D("o"): 1, D("x"): 10}}  # x is used in another repository too
        rows = U.untagged_rows(revs, blobs, {"a": {D("t")}, "b": {D("o")}})
        self.assertEqual(rows, {"a": [{"digest": D("i"), "size": 22, "frees": 22, "pushed": 3, "index": True},  # its platform goes with it
                                      {"digest": D("u"), "size": 111, "frees": 1, "pushed": 2, "index": False}]})  # s and x stay for others

    def test_scan_without_storage_reads_over_the_api(self):
        image = b'{"config":{"digest":"%s","size":3},"layers":[]}' % D("1").encode()
        seen = []

        class Client:
            def manifest(self, repo, ref, head=False):
                seen.append((repo, ref))
                return image, "", ref
        st = P.State(clock=Clock())
        st.update({"a"}, {"a:1": D("a"), "a:2": D("a")})
        u = U.Usage(Client(), st, None, clock=Clock())
        out = u.scan()
        self.assertEqual((out["total"], out["disk"], out["ages"], out["mount"]), (len(image) + 3, None, {}, False))
        self.assertEqual(seen, [("a", D("a"))])  # one read for two tags on a digest
        u.scan()
        self.assertEqual(len(seen), 1)  # a digest never changes, so it is not read again


class UsageRetry(unittest.TestCase):
    def test_a_failed_manifest_read_is_tried_again_next_scan(self):
        image = b'{"config":{"digest":"%s","size":3},"layers":[]}' % D("1").encode()
        up = [False]

        class Client:
            def manifest(self, repo, ref, head=False):
                if not up[0]:
                    raise R.RegistryError(502, "down")
                return image, "", ref
        st = P.State(clock=Clock())
        st.update({"a"}, {"a:1": D("a")})
        u = U.Usage(Client(), st, None, clock=Clock())
        self.assertEqual(u.scan()["total"], 0)
        up[0] = True
        self.assertEqual(u.scan()["total"], len(image) + 3)


class MemClient:
    """A registry in memory: tags, manifests and blobs, with the calls the bin makes."""
    def __init__(self):
        self.tag_map, self.store, self.blobs, self.puts, self.fail_delete = {}, {}, set(), [], 0

    def add(self, repo, body, mtype, tags=()):
        digest = R.hashed(body, "sha256:")
        self.store[digest] = (body, mtype)
        for t in tags:
            self.tag_map.setdefault(repo, {})[t] = digest
        return digest

    def tags(self, repo):
        return list(self.tag_map.get(repo, {}))

    def manifest(self, repo, ref, head=False):
        digest = self.tag_map.get(repo, {}).get(ref, ref)
        if digest not in self.store:
            raise R.RegistryError(404, "unknown")
        body, mtype = self.store[digest]
        return body, mtype, digest

    def delete_enabled(self):
        return True

    def call(self, method, path, headers=None, body=None, ok=(200,)):
        repo, _, ref = path[4:].partition("/manifests/")
        if method == "DELETE":
            if self.fail_delete:
                raise R.RegistryError(self.fail_delete, "boom")
            if not R.DIGEST_RE.fullmatch(ref):  # registry:2 deletes by digest only
                raise R.RegistryError(400, "registry said 400 DIGEST_INVALID")
            self.store.pop(ref, None)
            self.tag_map[repo] = {t: d for t, d in self.tag_map[repo].items() if d != ref}
        elif method == "PUT":
            digest = R.hashed(body, "sha256:")
            self.puts.append((repo, ref))
            self.store[digest] = (body, headers["Content-Type"])
            if not R.DIGEST_RE.fullmatch(ref):
                self.tag_map.setdefault(repo, {})[ref] = digest
        return 201, {}, b""

    def open(self, method, path):
        class Resp:
            status = 200 if path.rsplit("/", 1)[1] in self.blobs else 404
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return Resp()


def image_body(*layers):
    return json.dumps({"config": {"digest": D("c"), "size": 3}, "layers": [{"digest": d, "size": 10} for d in layers]}).encode()


class RecycleBin(unittest.TestCase):
    def setUp(self):
        self.clk = Clock()
        self.state = P.State(clock=self.clk)
        self.bin = B.Bin(self.state, 7, clock=self.clk)
        self.c = MemClient()
        self.c.blobs = {D("c"), D("1"), D("2")}
        self.digest = self.c.add("a/app", image_body(D("1"), D("2")), IMG, ["1", "latest"])

    def test_delete_goes_to_the_bin_one_entry_per_tag_and_restore_puts_the_same_bytes_back(self):
        before = self.c.store[self.digest][0]
        R.delete(self.c, "a/app", self.digest, bin=self.bin)
        self.assertEqual(self.c.tags("a/app"), [])
        got = self.bin.list()
        self.assertEqual(sorted((e["tag"], e["digest"], e["size"]) for e in got), [("1", self.digest, 23), ("latest", self.digest, 23)])
        out = self.bin.restore(self.c, next(e["id"] for e in got if e["tag"] == "1"))
        self.assertEqual(out, {"repo": "a/app", "tag": "1", "digest": self.digest})
        self.assertEqual(self.c.tag_map["a/app"], {"1": self.digest})
        self.assertEqual(self.c.store[self.digest][0], before)  # the same bytes, so the same digest
        self.assertEqual([e["tag"] for e in self.bin.list()], ["latest"])
        self.assertEqual(self.c.puts, [("a/app", "1")])

    def test_a_restored_tag_is_recorded_as_restored_with_its_old_times(self):
        self.state.baselined = True
        self.state.update({"a/app"}, {"a/app:1": self.digest, "a/app:latest": self.digest})
        self.clk.now = 2000.0
        R.delete(self.c, "a/app", self.digest, bin=self.bin)
        self.state.update({"a/app"}, {})  # the walk sees both tags gone
        self.clk.now = 3000.0
        self.bin.restore(self.c, next(e["id"] for e in self.bin.list() if e["tag"] == "1"))
        other = self.c.add("a/app", image_body(D("1")), IMG, ["2"])  # a real push in the same walk
        ev = self.state.update({"a/app"}, {"a/app:1": self.digest, "a/app:2": other})
        self.assertEqual(sorted((e["ref"], e["type"]) for e in ev), [("a/app:1", "restored"), ("a/app:2", "new")])
        self.assertEqual((self.state.tags["a/app:1"]["changed"], self.state.tags["a/app:1"]["first"]), (1000.0, 1000.0))  # back in its place
        self.assertEqual(self.state.tags["a/app:2"]["changed"], 3000.0)
        self.assertTrue(P.well_formed(json.loads(self.state.dump())))  # a state file with a restored event reads back

    def test_an_untagged_image_is_deleted_by_digest_into_the_bin_and_restored_by_digest(self):
        old = self.c.add("a/app", image_body(D("1")), IMG, [])  # pushed over: no tag
        out = R.delete_untagged(self.c, "a/app", [old, self.digest, D("9")], {old, self.digest}, bin=self.bin)
        self.assertEqual([(r["digest"], r["status"]) for r in out], [(old, "deleted"), (self.digest, "failed"), (D("9"), "skipped")])
        self.assertIn("not untagged any more: 1, latest", out[1]["error"])  # tagged since the scan: kept
        self.assertNotIn(old, self.c.store)
        (e,) = self.bin.list()
        self.assertEqual((e["tag"], e["digest"]), ("", old))
        self.bin.restore(self.c, e["id"])
        self.assertIn(old, self.c.store)
        self.assertEqual(self.c.puts, [("a/app", old)])  # by digest, no tag made
        self.assertEqual(self.c.tag_map["a/app"], {"1": self.digest, "latest": self.digest})
        with self.assertRaises(R.RegistryError):
            R.delete_untagged(self.c, "a/app", [], set())

    def test_restore_checks_every_blob_and_changes_nothing_when_one_is_gone(self):
        R.delete(self.c, "a/app", self.digest, bin=self.bin)
        self.c.blobs.discard(D("2"))  # garbage collection ran
        with self.assertRaises(R.RegistryError) as e:
            self.bin.restore(self.c, self.bin.list()[0]["id"])
        self.assertEqual(e.exception.status, 409)
        self.assertIn("garbage collection already removed 1 blob", e.exception.message)
        self.assertEqual((self.c.puts, len(self.bin.list())), ([], 2))

    def test_restore_refuses_a_tag_that_points_elsewhere_now(self):
        R.delete(self.c, "a/app", self.digest, bin=self.bin)
        other = self.c.add("a/app", image_body(D("1")), IMG, ["1"])
        with self.assertRaises(R.RegistryError) as e:
            self.bin.restore(self.c, next(x["id"] for x in self.bin.list() if x["tag"] == "1"))
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(self.c.tag_map["a/app"]["1"], other)

    def test_an_index_comes_back_with_its_children_first(self):
        k1, k2 = self.c.add("a/app", image_body(D("1")), IMG), self.c.add("a/app", image_body(D("2")), IMG)
        index = ('{"manifests":[{"digest":"%s"},{"digest":"%s"}]}' % (k1, k2)).encode()
        top = self.c.add("a/app", index, IDX, ["multi"])
        self.c.puts.clear()
        R.delete(self.c, "a/app", top, with_children=True, bin=self.bin)
        self.assertNotIn(k1, self.c.store)
        (entry,) = [e for e in self.bin.list() if e["tag"] == "multi"]
        self.assertEqual(entry["manifests"], 3)
        self.bin.restore(self.c, entry["id"])
        self.assertEqual(self.c.puts[-1], ("a/app", "multi"))  # the tag last
        self.assertEqual({p[1] for p in self.c.puts[:-1]}, {k1, k2})
        self.assertEqual(self.c.tag_map["a/app"]["multi"], top)

    def test_entries_expire_after_the_retention(self):
        R.delete(self.c, "a/app", self.digest, bin=self.bin)
        self.clk.now += 6 * 86400
        self.assertEqual(len(self.bin.list()), 2)
        self.clk.now += 2 * 86400
        self.assertEqual(self.bin.list(), [])
        self.assertEqual(self.state.bin, [])  # dropped from the state as well
        with self.assertRaises(R.RegistryError):
            self.bin.restore(self.c, "gone")

    def test_a_refused_delete_leaves_no_entry_but_a_timeout_keeps_it(self):
        self.c.fail_delete = 403
        with self.assertRaises(R.RegistryError):
            R.delete(self.c, "a/app", self.digest, bin=self.bin)
        self.assertEqual(self.bin.list(), [])
        self.c.fail_delete = 502  # the registry may have processed it
        with self.assertRaises(R.RegistryError):
            R.delete(self.c, "a/app", self.digest, bin=self.bin)
        self.assertEqual(len(self.bin.list()), 2)
        self.c.fail_delete = 0
        self.bin.restore(self.c, self.bin.list()[0]["id"])  # the tag is still there with the same digest: the push is harmless

    def test_manifests_are_stored_once_per_digest_and_forgotten_with_their_last_entry(self):
        R.delete(self.c, "a/app", self.digest, bin=self.bin)
        self.assertEqual(list(self.state.binm), [self.digest])  # two tags, one stored manifest
        one, other = [e["id"] for e in self.bin.list()]
        self.bin.purge(one)
        self.assertEqual(list(self.state.binm), [self.digest])
        self.bin.purge(other)
        self.assertEqual(self.state.binm, {})

    def test_the_stored_manifests_are_capped_by_size_oldest_entry_first(self):
        old = P.MAX_BIN_BYTES
        self.addCleanup(setattr, P, "MAX_BIN_BYTES", old)
        P.MAX_BIN_BYTES = 500
        d1 = self.c.add("b", image_body(D("1")), IMG, ["x"])
        d2 = self.c.add("b", image_body(D("1"), D("2")), IMG, ["y"])
        R.delete(self.c, "b", d1, bin=self.bin)
        self.clk.now += 1
        R.delete(self.c, "b", d2, bin=self.bin)
        self.assertEqual([e["tag"] for e in self.bin.list()], ["y"])  # the older one made room
        self.assertEqual(list(self.state.binm), [d2])

    def test_an_index_that_cannot_be_kept_whole_is_deleted_without_an_entry(self):
        k1 = self.c.add("a/app", image_body(D("1")), IMG)
        gone = "sha256:" + "9" * 64  # a child the registry cannot return
        index = ('{"manifests":[{"digest":"%s"},{"digest":"%s"}]}' % (k1, gone)).encode()
        top = self.c.add("a/app", index, IDX, ["broken"])
        out = R.delete(self.c, "a/app", top, with_children=True, bin=self.bin)  # no KeyError, no refusal
        self.assertIn(top, out)
        self.assertEqual([e for e in self.bin.list() if e["tag"] == "broken"], [])

    def test_purge_and_empty_only_forget_entries(self):
        R.delete(self.c, "a/app", self.digest, bin=self.bin)
        one, other = [e["id"] for e in self.bin.list()]
        self.bin.purge(one)
        self.assertEqual([e["id"] for e in self.bin.list()], [other])
        with self.assertRaises(R.RegistryError):
            self.bin.purge(one)
        self.assertEqual(self.bin.empty(), 1)
        self.assertEqual(self.bin.list(), [])

    def test_bulk_delete_and_move_use_the_bin(self):
        out = R.delete_tags(self.c, "a/app", ["1"], bin=self.bin)
        self.assertEqual(out[0]["status"], "deleted")
        self.assertEqual([e["tag"] for e in self.bin.list()], ["1"])  # the digest's other tag stays, so it is not in the bin
        self.assertEqual(self.c.tag_map["a/app"], {"latest": self.digest})
        c2 = MemClient()
        d2 = c2.add("src", image_body(D("1")), IMG, ["x"])
        c2.blobs = {D("c"), D("1")}
        R.move(c2, "src", "x", "dst", "y", bin=self.bin)
        self.assertEqual([(e["repo"], e["tag"]) for e in self.bin.list() if e["repo"] == "src"], [("src", "x")])
        self.assertEqual(c2.tag_map["dst"]["y"], d2)

    def test_the_bin_survives_a_restart_and_bad_entries_are_dropped(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        st = P.State(path, clock=self.clk)
        b = B.Bin(st, 7, clock=self.clk)
        R.delete(self.c, "a/app", self.digest, bin=b)
        st.save(force=True)
        again = B.Bin(P.State(path, clock=self.clk), 7, clock=self.clk)
        self.assertEqual(len(again.list()), 2)
        with open(path) as f:
            doc = json.load(f)
        doc["bin"].append({"id": "x", "repo": "../bad", "tag": "t"})
        doc["bin"].append({**doc["bin"][0], "id": "y", "kids": ["sha256:" + "8" * 64]})  # names a manifest that is not stored
        with open(path, "w") as f:
            json.dump(doc, f)
        self.assertEqual(len(B.Bin(P.State(path, clock=self.clk), 7, clock=self.clk).list()), 2)
        doc["binm"][self.digest]["b64"] = "!!not base64"
        with open(path, "w") as f:
            json.dump(doc, f)
        self.assertEqual(len(B.Bin(P.State(path, clock=self.clk), 7, clock=self.clk).list()), 0)

    def test_bin_off_deletes_as_before_and_readonly_refuses_the_actions(self):
        self.assertIsNone(S.Config({"UI_BIN_DAYS": "0"}).bin)
        self.assertEqual(S.Config({}).bin.days, 7)
        cfg = S.Config({"UI_BIN_DAYS": "0"})
        cfg.client = self.c
        with self.assertRaises(R.RegistryError) as e:
            S.routes(cfg)[1]["/api/bin/empty"]({})
        self.assertEqual(e.exception.status, 404)
        self.assertEqual(S.routes(cfg)[0]["/api/bin"]({}), {"days": 0, "entries": []})
        for path in ("/api/bin/restore", "/api/bin/delete", "/api/bin/empty"):
            self.assertIn(path, S.routes(cfg)[1])  # mutate() refuses every POST route in read-only mode and without a login


class Late(Clock):
    """A clock after every time the seed tests use (2033)."""
    def __init__(self):
        self.now = 2e9


class SeedClient:
    """A registry whose images carry a config blob with a build time. repos: {repo: {tag: digest}}, built: {digest: RFC 3339 time}."""
    def __init__(self, repos, built):
        self.repos, self.built, self.reads = repos, built, 0

    def catalog(self):
        return list(self.repos)

    def tags(self, r):
        return list(self.repos[r])

    def manifest(self, r, ref, head=False):
        digest = self.repos[r].get(ref, ref)
        if head:
            return b"", IMG, digest
        self.reads += 1
        return b'{"config":{"digest":"%s"}}' % (D("c").encode() if digest not in self.built else ("sha256:c" + digest[8:]).encode()), IMG, digest

    def call(self, method, path, headers=None, body=None, ok=(200,)):
        tail = path.rsplit(":", 1)[1][1:]  # the config digest is the image digest with its first character replaced
        made = next((t for d, t in self.built.items() if d[8:] == tail), None)
        return 200, {}, (json.dumps({"created": made}) if made else "{}").encode()


class SeedRecent(unittest.TestCase):
    """The first walk stamps every existing tag with a real time, so Recent is not empty after a start."""
    def test_baseline_seeds_events_oldest_first_from_the_build_time(self):
        reg = SeedClient({"a": {"1": D("1"), "2": D("2"), "3": D("3")}}, {D("1"): "2026-10-03T00:00:00Z", D("2"): "2026-10-01T00:00:00.123456789Z"})
        st = P.State(clock=Late(), max_age=10**9)
        p = P.Poller(reg, st)
        p.cycle()
        evs = list(st.events)
        self.assertEqual([(e["ref"], e["type"], e["src"]) for e in evs], [("a:2", "new", "config"), ("a:1", "new", "config")])  # a:3 has no build time: skipped
        self.assertEqual([e["t"] for e in evs], [1790812800.123456, 1790985600.0])
        self.assertTrue(st.baselined)
        self.assertEqual([e["seq"] for e in evs], [1, 2])  # newest has the highest seq
        self.assertEqual({k: v["changed"] for k, v in st.tags.items()}, {"a:1": 0, "a:2": 0, "a:3": 0})  # a build time is not a push time
        n = reg.reads
        p.cycle()
        self.assertEqual(len(st.events), 2)  # nothing new on the next walk
        self.assertEqual(reg.reads, n)

    def test_storage_time_wins_over_the_build_time(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        link = os.path.join(root, R.STORAGE, "repositories/a/_manifests/tags/1/index/sha256", "1" * 64, "link")
        os.makedirs(os.path.dirname(link))
        with open(link, "w"):
            pass
        os.utime(link, (1.9e9, 1.9e9))
        reg = SeedClient({"a": {"1": D("1")}}, {D("1"): "2026-10-03T00:00:00Z"})
        st = P.State(clock=Late(), max_age=10**9)
        p = P.Poller(reg, st, mount=root)
        p.cycle()
        (e,) = st.events
        self.assertEqual((e["t"], e["src"]), (1.9e9, "storage"))
        self.assertEqual(st.tags["a:1"]["changed"], 1.9e9)  # the tag link's time is the push time
        self.assertEqual(p.created, {})  # no config was read for it

    def test_a_restart_with_a_state_file_adds_no_events(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        reg = SeedClient({"a": {"1": D("1")}}, {D("1"): "2026-10-03T00:00:00Z"})
        st = P.State(path, clock=Late(), max_age=10**9)
        P.Poller(reg, st).cycle()
        st.save(force=True)
        again = P.State(path, clock=Late(), max_age=10**9)
        P.Poller(reg, again).cycle()
        self.assertEqual(list(again.events), list(st.events))
        self.assertEqual(len(again.events), 1)

    def test_seeds_keep_the_event_caps_newest_first(self):
        reg = SeedClient({"a": {str(i): D(str(i)) for i in range(1, 6)}}, {D(str(i)): f"2026-10-0{i}T00:00:00Z" for i in range(1, 6)})
        st = P.State(clock=Late(), max_events=3, max_age=10**9)
        P.Poller(reg, st).cycle()
        self.assertEqual([e["ref"] for e in st.events], ["a:3", "a:4", "a:5"])  # the oldest two are dropped

    def test_a_tag_pushed_during_the_baseline_is_not_given_a_seed_time(self):
        reg = SeedClient({"a": {"1": D("1")}}, {D("1"): "2026-10-03T00:00:00Z"})
        st = P.State(clock=Late(), max_age=10**9)
        st.mark_baselined()
        P.Poller(reg, st).cycle()
        (e,) = st.events
        self.assertNotIn("src", e)  # seen live, with the time it was seen
        self.assertEqual(st.tags["a:1"]["changed"], e["t"])

    def test_an_old_state_file_forgets_first_walk_push_times(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "state.json")
        doc = {"v": 1, "since": 1, "baselined": True, "seq": 0, "events": [],
               "tags": {"a:1": {"digest": "d1", "first": 5, "changed": 5}, "a:2": {"digest": "d2", "first": 5, "changed": 9}}}
        with open(path, "w") as f:
            json.dump(doc, f)
        tags = P.State(path, clock=Late()).tags
        self.assertEqual((tags["a:1"]["changed"], tags["a:2"]["changed"]), (0, 9))  # the first walk's time is dropped, a seen change kept


class SeedRecentLater(unittest.TestCase):
    def test_seeds_from_later_cycles_keep_time_order_and_are_not_in_the_future(self):
        reg = SeedClient({"a": {"1": D("1")}, "b": {"2": D("2")}}, {D("1"): "2026-10-05T00:00:00Z", D("2"): "2026-10-01T00:00:00Z"})
        st = P.State(clock=Late(), max_age=10**9)
        p = P.Poller(reg, st, max_tags=1)  # one repository per cycle
        p.cycle()
        p.cycle()
        self.assertEqual([e["ref"] for e in st.events], ["b:2", "a:1"])  # b is older although it came later
        self.assertEqual([e["ref"] for e in st.snapshot(1)["events"]], ["a:1"])
        reg2 = SeedClient({"a": {"1": D("1")}}, {D("1"): "2099-01-01T00:00:00Z"})
        st2 = P.State(clock=Late(), max_age=10**9)
        P.Poller(reg2, st2).cycle()
        self.assertEqual(st2.events[0]["t"], 2e9)  # clamped to now

    def test_a_failing_registry_skips_the_seed_without_blocking_the_baseline(self):
        reg = SeedClient({"a": {"1": D("1")}}, {D("1"): "2026-10-05T00:00:00Z"})
        original, down = reg.call, [True]

        def call(*a, **k):
            if down[0]:
                raise R.RegistryError(502, "down")
            return original(*a, **k)
        reg.call = call
        st = P.State(clock=Late(), max_age=10**9)
        p = P.Poller(reg, st)
        p.cycle()
        self.assertEqual((list(st.events), st.baselined, p.created), ([], True, {}))  # nothing remembered, so a tag on that digest is tried again


class RecentFloor(unittest.TestCase):
    def test_old_tags_still_fill_recent_up_to_the_floor(self):
        clk = Clock()
        clk.now = 1794000000.0
        dg = lambda i: "sha256:" + format(i, "064x")  # noqa: E731
        made = lambda i: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clk.now - 90 * 86400 - i * 60))  # noqa: E731
        reg = SeedClient({"a": {str(i): dg(i) for i in range(1, 201)}}, {dg(i): made(i) for i in range(1, 201)})
        st = P.State(clock=clk)  # the defaults: 1000 events, 30 days
        P.Poller(reg, st, max_tags=500).cycle()
        self.assertEqual(len(st.events), 100)  # 200 tags, all 90 days old: the newest 100 stay
        times = [e["t"] for e in st.events]
        self.assertEqual(times, sorted(times))
        self.assertTrue(all(clk.now - t > 30 * 86400 for t in times))
        self.assertEqual(min(times), clk.now - 90 * 86400 - 100 * 60)  # tag 100 is the oldest kept

    def test_beyond_the_floor_age_still_prunes(self):
        clk = Clock()
        s = P.State(clock=clk, max_age=100, keep=2)
        s.mark_baselined()
        for i in range(5):
            s.update({"a"}, {f"a:{j}": f"d{j}" for j in range(i + 1)})
        clk.now += 500
        s.update({"a"}, {f"a:{j}": f"d{j}" for j in range(5)})
        self.assertEqual(len(s.events), 2)


def node_at(tree, path):
    """The folder or repository node at a path of the usage map."""
    n = tree
    for part in path.split("/") if path else []:
        n = next(k for k in n["kids"] if k.get("name") == part and k["kind"] in ("folder", "repo"))
    return n


def sub(n, kind):
    return [k for k in n["kids"] if k["kind"] == kind]


class UsageDepth(unittest.TestCase):
    TAGS = {"org/team-a/backend/api/v:1": D("1"), "org/team-a/backend/api:1": D("1"), "org/team-a/backend/worker:1": D("2"), "org/team-b/web:1": D("3"), "solo:1": D("4")}
    BLOBS = {D("1"): blobs_(base=50, sub=20, a=10), D("2"): blobs_(base=50, sub=20, w=5), D("3"): blobs_(base=50, o=1), D("4"): blobs_(x=3)}

    def test_the_map_follows_every_path_segment(self):
        r = U.analyse({"a/b/c/d/e:1": D("1")}, {D("1"): blobs_(l=7)})
        n = r["tree"]
        for part in ("a", "b", "c", "d"):
            (n,) = [k for k in n["kids"] if k["kind"] in ("folder", "repo")]
            self.assertEqual((n["name"], n["kind"], n["size"], n["tags"]), (part, "folder", 7, 1))
        (repo,) = n["kids"]
        self.assertEqual((repo["name"], repo["kind"], repo["path"], repo["repo"]), ("e", "repo", "a/b/c/d/e", "a/b/c/d/e"))
        self.assertEqual(sub(repo, "tag")[0]["size"], 7)

    def test_layers_shared_by_two_leaves_of_a_subfolder_land_on_that_subfolder(self):
        r = U.analyse(self.TAGS, self.BLOBS)
        backend = node_at(r["tree"], "org/team-a/backend")
        (strip,) = sub(backend, "shared")
        self.assertEqual((strip["size"], strip["path"]), (20, "org/team-a/backend"))  # sub: api and worker, not web
        self.assertEqual(strip["sharers"], [("api", 20), ("worker", 20)])
        self.assertEqual(node_at(r["tree"], "org/team-a/backend/api")["size"], 10 + 0)  # its own layer only: the digest has two tags, one leaf
        (top,) = sub(node_at(r["tree"], "org"), "shared")  # base: three repositories under two team folders
        self.assertEqual((top["size"], top["name"]), (50, "Layers used by more than one item in org"))
        self.assertEqual(sorted(top["sharers"]), [("team-a", 50), ("team-b", 50)])  # counted once for each folder, not for each repository

    def test_the_root_strip_says_what_it_is_and_who_shares_it(self):
        r = U.analyse({"a/x:1": D("1"), "b/y:1": D("2")}, {D("1"): blobs_(s=9, p=1), D("2"): blobs_(s=9)})
        (strip,) = sub(r["tree"], "shared")
        self.assertEqual((strip["name"], strip["size"], strip["sharers"]), ("Layers used by more than one top-level folder", 9, [("a", 9), ("b", 9)]))
        self.assertEqual(r["tree"]["size"], r["total"])

    def test_a_path_can_be_a_repository_and_a_folder(self):
        r = U.analyse({"a:1": D("1"), "a/b:1": D("2")}, {D("1"): blobs_(s=4, x=1), D("2"): blobs_(s=4)})
        a = node_at(r["tree"], "a")
        self.assertEqual(a["kind"], "repo")
        (strip,) = sub(a, "shared")
        self.assertEqual((strip["size"], strip["sharers"]), (4, [("(this repository)", 4), ("b", 4)]))
        self.assertEqual([k["name"] for k in sub(a, "repo")], ["b"])
        self.assertEqual(len(sub(a, "tag")), 1)

    def test_every_node_is_the_sum_of_its_kids_and_the_top_is_the_total(self):
        r = U.analyse(self.TAGS, self.BLOBS, {D("a"): (5, "atime")})

        def check(n):
            if n["kids"]:
                self.assertEqual(n["size"], sum(k["size"] for k in n["kids"]), n["name"])
                for k in n["kids"]:
                    check(k)
        check(r["tree"])
        self.assertEqual(r["tree"]["size"], r["total"])
        self.assertEqual(r["tree"]["tags"], 5)

    def test_held_counts_shared_layers_in_every_folder_that_uses_them(self):
        r = U.analyse(self.TAGS, self.BLOBS)
        web = node_at(r["tree"], "org/team-b/web")
        self.assertEqual((web["size"], web["held"]), (1, 51))
        self.assertEqual(node_at(r["tree"], "org/team-a/backend")["held"], 50 + 20 + 10 + 5)  # base, sub, a and w once each
        self.assertEqual(r["repos"]["org/team-a/backend/worker"], 75)

    def test_charts_and_other_artifacts_are_counted_and_carry_their_kind(self):
        tags = {"charts/web:1.0": D("1"), "charts/db:0.4": D("2"), "img:1": D("3")}
        r = U.analyse(tags, {D("1"): blobs_(c=2, l=30), D("2"): blobs_(c2=2, l2=20), D("3"): blobs_(x=5)}, kinds={D("1"): "helm", D("2"): "helm"})
        self.assertEqual(r["total"], 59)
        charts = node_at(r["tree"], "charts")
        self.assertEqual((charts["size"], charts["tags"]), (54, 2))
        self.assertEqual(node_at(r["tree"], "charts/web")["type"], "helm")
        self.assertNotEqual(node_at(r["tree"], "img").get("type"), "helm")
        self.assertEqual(sub(node_at(r["tree"], "charts/web"), "tag")[0]["type"], "helm")

    def test_only_the_tags_of_a_repository_fold_never_folders_or_repositories(self):
        n = U.MAX_LEAVES + 5
        many_repos = {f"ns/r{i}:t": D(format(i, "x")) for i in range(1, n)}
        r = U.analyse(many_repos, {D(format(i, "x")): {D(f"b{i}"): i} for i in range(1, n)})
        self.assertEqual(len(node_at(r["tree"], "ns")["kids"]), n - 1)
        many_tags = {f"r:{i}": D(format(i, "x")) for i in range(1, n)}
        repo = node_at(U.analyse(many_tags, {D(format(i, "x")): {D(f"b{i}"): i} for i in range(1, n)})["tree"], "r")
        self.assertEqual(len(repo["kids"]), U.MAX_LEAVES)
        other = repo["kids"][-1]
        self.assertTrue(other["name"].startswith("other (") and other["kind"] == "other")
        self.assertEqual(other["tags"], (n - 1) - (U.MAX_LEAVES - 1))

    def test_a_tag_that_holds_no_layer_of_its_own_is_still_listed(self):
        r = U.analyse({"r:1": D("1"), "r:2": D("2")}, {D("1"): blobs_(base=40, a=5), D("2"): blobs_(base=40)})
        repo = node_at(r["tree"], "r")
        self.assertEqual(sorted((k["name"], k["size"], k["held"]) for k in sub(repo, "tag")), [("1", 5, 45), ("2", 0, 40)])
        self.assertEqual((sub(repo, "shared")[0]["name"], sub(repo, "shared")[0]["size"]), ("Layers used by more than one tag", 0 + 40))

    def test_unread_manifests_are_listed_and_not_counted(self):
        st = P.State(clock=Clock())
        st.update({"a"}, {"a:1": D("1"), "a:2": D("2")})
        st.mark_baselined()

        class Client:
            def manifest(self, repo, ref, head=False):
                if ref == D("2"):
                    raise R.RegistryError(500, "boom")
                return b'{"config":{"digest":"%s","size":3},"layers":[]}' % D("c").encode(), "", ref
        out = U.Usage(Client(), st, None, clock=Clock()).scan()
        self.assertEqual(out["unread"], {"count": 1, "first": ["a:2"]})
        self.assertEqual(out["tags"], 2)


class UsageRescan(unittest.TestCase):
    def test_a_change_rescans_after_the_gap_and_a_quiet_registry_waits_the_interval(self):
        due = U.scan_due
        self.assertTrue(due(100, None, 3600, 5, None))  # the first scan
        self.assertFalse(due(100 + 30, 100, 3600, 5, 5))  # nothing changed
        self.assertFalse(due(100 + 30, 100, 3600, 6, 5))  # changed, but a scan ran less than a minute ago
        self.assertTrue(due(100 + 61, 100, 3600, 6, 5))  # a push or delete since the last scan: the sizes follow it
        self.assertTrue(due(100 + 3600, 100, 3600, 5, 5))  # the interval


class UsageSubrepos(unittest.TestCase):
    def test_a_repository_with_sub_repositories_has_figures_of_its_own(self):
        r = U.analyse({"a:1": D("1"), "a/b:1": D("2"), "a/b:2": D("3")}, {D("1"): blobs_(s=4, x=1), D("2"): blobs_(s=4, y=10), D("3"): blobs_(z=7)})
        a = node_at(r["tree"], "a")
        self.assertEqual((a["size"], a["own_size"], a["own_held"]), (4 + 1 + 10 + 7, 1, 5))  # the folder sums what is under it, the repository only its own tag (s is shared with a/b)
        self.assertEqual(node_at(r["tree"], "a/b")["own_size"], 10 + 7)

    def test_layers_shared_by_the_tags_of_one_repository_list_no_sharers(self):
        r = U.analyse({"r:1": D("1"), "r:2": D("2")}, {D("1"): blobs_(s=5), D("2"): blobs_(s=5)})
        (strip,) = sub(node_at(r["tree"], "r"), "shared")
        self.assertEqual(strip["sharers"], [])
        self.assertTrue(strip["one_repo"])


class DropPrivileges(unittest.TestCase):
    """server.drop_privileges, linuxserver-style: os calls are mocked, so the test asserts the drop sequence and the
    state-dir creation, not the actual uid change. Image starts as root and drops to PUID:PGID (default 65534)."""
    def _run(self, env, uid, setuid_side=None, exists=True):
        setuid_side = setuid_side or self._block_regain
        calls = []
        def rec(name):
            def f(*a):
                calls.append((name, *a))
                if name == "setuid":
                    return setuid_side(a[0])
            return f
        with unittest.mock.patch.multiple(S.os, getuid=lambda: uid, getgid=lambda: 200, setuid=rec("setuid"),
                                          setgid=rec("setgid"), setgroups=rec("setgroups"), chown=rec("chown"),
                                          makedirs=rec("makedirs")), \
             unittest.mock.patch.object(S.os.path, "exists", lambda p: exists):
            S.drop_privileges(env)
        return calls

    @staticmethod
    def _block_regain(u):
        if u == 0:
            raise OSError(1, "Operation not permitted")

    def _setuids(self, calls):
        return [c for c in calls if c[0] == "setuid"]

    def _first(self, calls, name):
        return next(c for c in calls if c[0] == name)

    def test_root_without_puid_drops_to_65534(self):
        calls = self._run({}, 0)
        self.assertIn(("setgroups", [65534]), calls)
        self.assertEqual(self._first(calls, "setgid"), ("setgid", 65534))
        self.assertEqual(self._setuids(calls), [("setuid", 65534), ("setuid", 0)])
        self.assertLess(calls.index(("setgid", 65534)), calls.index(("setuid", 65534)))

    def test_root_with_puid_drops_and_verifies(self):
        calls = self._run({"PUID": "1000", "PGID": "1000"}, 0)
        self.assertIn(("setgroups", [1000]), calls)
        self.assertEqual(self._first(calls, "setgid"), ("setgid", 1000))
        self.assertEqual(self._setuids(calls), [("setuid", 1000), ("setuid", 0)])
        self.assertLess(calls.index(("setgid", 1000)), calls.index(("setuid", 1000)))

    def test_puid_zero_pgid_zero_stays_root(self):
        calls = self._run({"PUID": "0", "PGID": "0"}, 0)
        self.assertEqual(self._setuids(calls), [])  # no drop
        self.assertFalse([c for c in calls if c[0] == "setgid"])

    def test_puid_pgid_win_over_uid_gid(self):
        calls = self._run({"PUID": "1000", "UID": "5", "PGID": "1000", "GID": "9"}, 0)
        self.assertEqual(self._setuids(calls)[0], ("setuid", 1000))
        self.assertEqual(self._first(calls, "setgid"), ("setgid", 1000))

    def test_uid_gid_aliases_used_when_puid_pgid_absent(self):
        calls = self._run({"UID": "1000", "GID": "1000"}, 0)
        self.assertEqual(self._setuids(calls)[0], ("setuid", 1000))
        self.assertEqual(self._first(calls, "setgid"), ("setgid", 1000))

    def test_gid_defaults_to_puid_when_only_puid_given(self):
        calls = self._run({"PUID": "1000"}, 0)
        self.assertEqual(self._first(calls, "setgid"), ("setgid", 1000))

    def test_state_dir_created_owned_by_target_before_drop(self):
        calls = self._run({"PUID": "1000", "PGID": "1000", "UI_STATE_DIR": "/state"}, 0, exists=False)
        self.assertIn(("makedirs", "/state"), calls)
        self.assertIn(("chown", "/state", 1000, 1000), calls)
        self.assertLess(calls.index(("chown", "/state", 1000, 1000)), calls.index(("setuid", 1000)))

    def test_existing_state_dir_is_not_touched(self):
        calls = self._run({"PUID": "1000", "PGID": "1000", "UI_STATE_DIR": "/state"}, 0, exists=True)
        self.assertFalse([c for c in calls if c[0] in ("makedirs", "chown")])

    def test_nonroot_matching_puid_does_not_setuid(self):
        self.assertEqual(self._setuids(self._run({"PUID": "1000"}, 1000)), [])

    def test_nonroot_other_puid_warns_but_does_not_setuid(self):
        self.assertEqual(self._setuids(self._run({"PUID": "1000"}, 1001)), [])

    def test_nonroot_creates_missing_state_dir_as_self(self):
        calls = self._run({"UI_STATE_DIR": "/state"}, 1000, exists=False)
        self.assertIn(("makedirs", "/state"), calls)
        self.assertEqual(self._setuids(calls), [])

    def test_noninteger_puid_exits(self):
        with self.assertRaises(SystemExit):
            self._run({"PUID": "notanint"}, 0)

    def test_verify_failure_exits(self):
        with self.assertRaises(SystemExit):  # setuid(0) does not raise, so uid 0 can be regained
            self._run({"PUID": "1000", "PGID": "1000"}, 0, setuid_side=lambda u: None)

    def test_missing_caps_exit_names_the_caps(self):
        def boom(*a):
            raise OSError(1, "Operation not permitted")
        with unittest.mock.patch.multiple(S.os, getuid=lambda: 0, getgid=lambda: 200, setgroups=lambda *a: None,
                                          setgid=boom, setuid=lambda *a: None, makedirs=lambda *a: None), \
             unittest.mock.patch.object(S.os.path, "exists", lambda p: True):
            with self.assertRaises(SystemExit) as cm:
                S.drop_privileges({"PUID": "1000", "PGID": "1000"})
        self.assertIn("CAP_SETUID", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
