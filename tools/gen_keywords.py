"""Write tinypg/keywords.py from PostgreSQL's keyword list (lesson 22).

    python3 tools/gen_keywords.py POSTGRES_SOURCE/src/include/parser/kwlist.h
"""

import os
import re
import sys
import textwrap

from pgrec import REPO

NAMES = {"U": "UNRESERVED", "C": "COL_NAME", "T": "TYPE_FUNC_NAME", "R": "RESERVED"}
with open(sys.argv[1]) as f:
    found = re.findall(r'^PG_KEYWORD\("(\w+)", \w+, (\w+)_KEYWORD, (\w+)\)', f.read(), re.M)
out = ['"""PostgreSQL 19.0\'s keywords, written by tools/gen_keywords.py from',
       'src/include/parser/kwlist.h."""', ""]
for letter, name in NAMES.items():
    words = " ".join(w for w, category, _ in found if category == name)
    out += [f'{name} = frozenset("""', *textwrap.wrap(words, 96), '""".split())', ""]
words = " ".join(w for w, _, label in found if label == "AS_LABEL")
out += ["# These can be a column's label only after AS.", 'AS_LABEL = frozenset("""',
        *textwrap.wrap(words, 96), '""".split())', "",
        "KEYWORDS = UNRESERVED | COL_NAME | TYPE_FUNC_NAME | RESERVED"]
with open(os.path.join(REPO, "tinypg", "keywords.py"), "w") as f:
    f.write("\n".join(out) + "\n")
print(len(found), "keywords")
