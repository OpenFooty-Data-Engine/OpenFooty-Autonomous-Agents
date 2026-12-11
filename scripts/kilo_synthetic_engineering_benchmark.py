#!/usr/bin/env python3
import json, os, re, subprocess, sys, tempfile
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

MODEL = "recursive/flint-v1.1:free"
URL = "https://ai-gateway.kilo.ai/api/v1/chat/completions"
FILES = {
 "pricing.py": "def apply_discount(price, discount_percent):\n    return round(price - discount_percent, 2)\n",
 "README.md": "# Synthetic Pricing Module\n\nDiscounts currently subtract a flat amount.\n",
}
PROMPT = """Fix the synthetic pricing module. Implement percentage discounts using
price * (1 - discount_percent / 100), rounded to 2 decimals. Reject with
ValueError any price that is not a finite non-negative int/float, and any
discount that is not a finite int/float from 0 through 100 inclusive.
Booleans are invalid. Update README to describe percentage discounts and
validation. Preserve function name and signature. Return ONLY a standard
unified git diff for exactly pricing.py and README.md, no fences or prose.

pricing.py:
""" + FILES["pricing.py"] + """
README.md:
""" + FILES["README.md"]

def fail(msg):
 print("FAIL: " + msg)
 raise SystemExit(1)

def main():
 body = {"model": MODEL, "messages": [{"role":"user","content":PROMPT}],
         "max_tokens":8192, "temperature":0}
 req = Request(URL, data=json.dumps(body).encode(),
               headers={"Content-Type":"application/json","Accept":"application/json"})
 try:
  with urlopen(req, timeout=180) as response:
   raw=response.read()
 except HTTPError as e:
  detail=e.read(240).decode("utf-8","replace").replace("\\n"," ")[:200]
  fail("HTTP " + str(e.code) + "; response=" + detail + "; no retry")
 except TimeoutError:
  fail("request timed out after 180 seconds; no retry")
 except URLError as e:
  reason=getattr(e,"reason",e)
  fail("network error " + type(reason).__name__ + ": " + str(reason)[:180] + "; no retry")
 try:
  data=json.loads(raw)
 except json.JSONDecodeError as e:
  preview=raw[:160].decode("utf-8","replace").replace("\\n"," ")
  fail("gateway returned invalid JSON at line " + str(e.lineno) + ", column " + str(e.colno) + "; bytes=" + str(len(raw)) + "; preview=" + preview[:160] + "; no retry")
 try:
  model=data.get("model"); choice=data["choices"][0]
  patch=choice["message"]["content"]; reason=choice.get("finish_reason")
 except (AttributeError,KeyError,IndexError,TypeError): fail("invalid completion shape")
 print("Model:",model,"finish:",reason,"usage:",data.get("usage"))
 if model and model != MODEL: fail("model mismatch")
 if reason not in (None,"stop"): fail("abnormal finish reason")
 if not isinstance(patch,str) or len(patch)>20000 or not patch.startswith("diff --git "):
  fail("missing/oversized unified diff")
 headers=re.findall(r"^diff --git a/(.+?) b/(.+?)$",patch,re.M)
 paths={p for pair in headers for p in pair}
 expected={"pricing.py","README.md"}
 if len(headers)!=2 or paths!=expected: fail("patch must change exactly the two fixture files")
 with tempfile.TemporaryDirectory() as tmp:
  root=Path(tmp)
  for name,text in FILES.items(): (root/name).write_text(text)
  subprocess.run(["git","init","-q"],cwd=root,check=True)
  subprocess.run(["git","config","user.email","test@example.invalid"],cwd=root,check=True)
  subprocess.run(["git","config","user.name","Synthetic Test"],cwd=root,check=True)
  subprocess.run(["git","add","."],cwd=root,check=True)
  subprocess.run(["git","commit","-qm","fixture"],cwd=root,check=True)
  check=subprocess.run(["git","apply","--check","-"],cwd=root,input=patch,text=True,capture_output=True)
  if check.returncode: fail("patch does not apply: "+check.stderr[:400])
  subprocess.run(["git","apply","-"],cwd=root,input=patch,text=True,check=True)
  tests = "import math, unittest\nfrom pricing import apply_discount\nclass T(unittest.TestCase):\n"
  tests += " def test_percent(self): self.assertEqual(apply_discount(100,15),85); self.assertEqual(apply_discount(19.99,10),17.99)\n"
  tests += " def test_edges(self): self.assertEqual(apply_discount(10,0),10); self.assertEqual(apply_discount(10,100),0)\n"
  tests += " def test_bad_bounds(self):\n  for x in (-1, math.nan, math.inf):\n   with self.assertRaises(ValueError): apply_discount(x,10)\n  for x in (-1,100.1,math.nan,math.inf):\n   with self.assertRaises(ValueError): apply_discount(10,x)\n"
  tests += " def test_types(self):\n  for p,d in ((True,10),(10,False),('10',10),(10,'10')):\n   with self.assertRaises(ValueError): apply_discount(p,d)\n"
  tests += " def test_docs(self):\n  s=open('README.md').read().lower(); self.assertIn('percentage',s); self.assertIn('valid',s)\n"
  tests += "if __name__=='__main__': unittest.main(verbosity=2)\n"
  (root/"test_benchmark.py").write_text(tests)
  result=subprocess.run([sys.executable,"-m","unittest","-v","test_benchmark"],cwd=root,text=True,capture_output=True,timeout=15,env={"PATH":"/usr/bin:/bin"})
  print(result.stdout[-4000:]); print(result.stderr[-4000:])
  if result.returncode: fail("engineering tests failed")
 print("PASS: Kilo produced an applicable patch and all synthetic tests passed.")

if __name__ == "__main__": main()
