import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.request import Request, urlopen

from piano import server
from piano.music import demo_project


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.runtime = Path(self.temporary.name)
        self.patch = patch.object(server, "RUNTIME", self.runtime)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.temporary.cleanup)
        self.project = demo_project()
        self.project["title"] = "已转换练习曲"
        self.project["source"] = {"kind": "audio", "filename": "练习曲.mp3"}

    def save(self, project_id, project, encoding="utf-8"):
        directory = self.runtime / project_id
        directory.mkdir()
        (directory / "project.json").write_text(
            json.dumps(project, ensure_ascii=False), encoding=encoding)

    def test_only_completed_scores_and_old_windows_encoding(self):
        self.save("a" * 32, self.project, "gb18030")
        self.save("b" * 32, self.project)
        self.save("c" * 32, {"notes": [], "groups": []})
        self.save("not-a-conversion", self.project)
        entries = server.library_entries()
        self.assertEqual({entry["id"] for entry in entries}, {"a" * 32, "b" * 32})
        self.assertTrue(all(entry["title"] == self.project["title"] for entry in entries))
        self.assertEqual(server.load_library_project("a" * 32), self.project)
        with self.assertRaises(ValueError):
            server.load_library_project("../outside")

    def test_library_refresh_only_reads_new_or_replaced_scores(self):
        first, second = "a" * 32, "b" * 32
        self.project["title"] = "练习 A"
        self.save(first, self.project)
        self.save(second, self.project)
        with patch.object(server, "load_library_project", wraps=server.load_library_project) as load:
            initial = server.library_entries()
            self.assertEqual(load.call_count, 2)
            initial[0]["title"] = "调用者修改"
            self.assertTrue(all(item["title"] == "练习 A" for item in server.library_entries()))
            self.assertEqual(load.call_count, 2)

            path = self.runtime / first / "project.json"
            stat = path.stat()
            replacement = path.with_suffix(".tmp")
            replacement.write_text(json.dumps({**self.project, "title": "练习 B"}, ensure_ascii=False),
                                   encoding="utf-8")
            os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            replacement.replace(path)
            updated = {item["id"]: item["title"] for item in server.library_entries()}
            self.assertEqual(updated, {first: "练习 B", second: "练习 A"})
            self.assertEqual(load.call_count, 3)

            path.unlink()
            self.assertEqual([item["id"] for item in server.library_entries()], [second])
            self.assertEqual(load.call_count, 3)

    def test_library_retries_incomplete_scores(self):
        project_id = "e" * 32
        self.save(project_id, self.project)
        path = self.runtime / project_id / "project.json"
        self.assertEqual(len(server.library_entries()), 1)
        data = path.read_bytes()
        path.write_bytes(data[:10])
        self.assertEqual(server.library_entries(), [])
        path.write_bytes(data)
        self.assertEqual(server.library_entries()[0]["id"], project_id)

    def test_score_replaced_during_read_is_retried(self):
        project_id = "f" * 32
        self.save(project_id, self.project)
        path = self.runtime / project_id / "project.json"
        read = server.load_library_project

        def replace_after_read(ident):
            previous = read(ident)
            replacement = path.with_suffix(".tmp")
            replacement.write_text(json.dumps({**self.project, "title": "新版练习曲"}), encoding="utf-8")
            replacement.replace(path)
            return previous

        with patch.object(server, "load_library_project", side_effect=replace_after_read):
            self.assertEqual(server.library_entries(), [])
        self.assertEqual(server.library_entries()[0]["title"], "新版练习曲")

    def test_history_loads_without_in_memory_jobs(self):
        self.save("a" * 32, self.project)
        http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(server.JOBS, {}, clear=True):
                base = f"http://127.0.0.1:{http.server_port}"
                with urlopen(base + "/api/library", timeout=5) as response:
                    self.assertEqual(json.load(response)["items"][0]["id"], "a" * 32)
                with urlopen(base + "/api/library/" + "a" * 32, timeout=5) as response:
                    self.assertEqual(json.load(response), self.project)
        finally:
            http.shutdown()
            http.server_close()
            thread.join(timeout=5)

    def test_original_audio_remains_available_after_restart(self):
        project_id = "d" * 32
        self.save(project_id, self.project)
        data = b"RIFF-original-upload"
        (self.runtime / project_id / "input.wav").write_bytes(data)
        project = server.load_library_project(project_id)
        self.assertEqual(project["source"]["audio_url"], f"/api/jobs/{project_id}/source-audio")
        http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{http.server_port}/api/jobs/{project_id}/source-audio", timeout=5) as response:
                self.assertEqual(response.headers.get_content_type(), "audio/wav")
                self.assertEqual(response.read(), data)
        finally:
            http.shutdown()
            http.server_close()
            thread.join(timeout=5)

    def test_search_reuses_converted_score_with_chinese_and_english_titles(self):
        self.project['title'] = '久石譲 - Summer'
        self.save('e' * 32, self.project)
        http = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            for query in ('summer', '菊次郎的夏天', '久石让 Summer'):
                request = Request(f'http://127.0.0.1:{http.server_port}/api/search-midi',
                                  data=json.dumps({'query': query}).encode(),
                                  headers={'Content-Type': 'application/json'})
                with urlopen(request, timeout=5) as response:
                    result = json.load(response)
                self.assertTrue(result['local'])
                self.assertEqual(result['project']['title'], self.project['title'])
                self.assertNotIn('job_id', result)
        finally:
            http.shutdown()
            http.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
