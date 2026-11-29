"""读取合成规程及交接记录，验证输入的原始字节。"""
import hashlib
import json
from pathlib import Path
import sys


def read_input(folder="fixtures"):
    root = Path(folder)
    digests = json.loads((root / "manifest.json").read_bytes())
    contents = {}
    for name in ("program.txt", "records.json"):
        raw = (root / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digests[name]:
            raise ValueError(f"资料原始字节与清单不符 {name}")
        contents[name] = raw
    return contents["program.txt"], json.loads(contents["records.json"])


if __name__ == "__main__":
    source, records = read_input(sys.argv[1] if len(sys.argv) == 2 else "fixtures")
    print(json.dumps({"bytes":len(source),"fields":sorted(records)},ensure_ascii=False))
