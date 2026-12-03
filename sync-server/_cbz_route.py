import pathlib

p = pathlib.Path(r"D:\dev\sakura-read\sync-server\server.py")
s = p.read_text(encoding="utf-8")

if ".cbz" not in s:
    s = s.replace(
        'if not (name.endswith(".txt") or name.endswith(".epub")):',
        'if not (name.endswith(".txt") or name.endswith(".epub") or name.endswith(".cbz")):',
        1,
    )
    s = s.replace(
        '            ep = name.endswith(".epub")',
        '            ep = name.endswith(".epub")\n            cbz = name.endswith(".cbz")',
        1,
    )
    cbz_block = '''            if cbz:
                meta = next(
                    (b for b in st0.get("books") or [] if b.get("path") == target), {}
                )
                try:
                    data = server_extras.build_cbz(
                        udir, target, meta.get("title") or "", meta.get("author") or ""
                    )
                except ValueError as e:
                    return self._json({"error": str(e)}, 404)
                server_extras.record_event(
                    udir,
                    "download",
                    {"ts": int(time.time()), "path": target,
                     "title": meta.get("title") or "", "kind": "cbz"},
                )
                return self._send(
                    200,
                    data,
                    "application/vnd.comicbook+zip",
                    {"Content-Disposition": 'attachment; filename="book.cbz"'},
                )
'''
    s = s.replace('            if ep:\n', cbz_block + '            if ep:\n', 1)

p.write_text(s, encoding="utf-8")
import ast

ast.parse(s)
print("cbz route patched")
