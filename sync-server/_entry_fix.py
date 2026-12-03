import pathlib

p = pathlib.Path(r"D:\dev\sakura-read\sync-server\server_extras.py")
s = p.read_text(encoding="utf-8")

start = s.index("        entries.append(\n            \"<entry>\"")
end = s.index('        )\n    next_link = ""', start) + len("        )\n")

new = '''        entries.append(
            "<entry>"
            "<title>%s</title>"
            "<id>urn:yingyue:book:%s</id>"
            "<updated>%s</updated>"
            "<author><name>%s</name></author>"
            '<link rel="http://opds-spec.org/image" type="image/jpeg" '
            'href="%s/opds/cover/%s"/>'
            "%s"
            '<content type="text">%s</content>'
            "</entry>"
            % (
                _xml_escape(title),
                key,
                updated,
                _xml_escape(author),
                _xml_escape(base_url.rstrip("/")),
                key,
                acq_links,
                _xml_escape(b.get("intro") or ""),
            )
        )
'''
s = s[:start] + new + s[end:]
p.write_text(s, encoding="utf-8")
import ast

ast.parse(s)
print("entry template fixed")
