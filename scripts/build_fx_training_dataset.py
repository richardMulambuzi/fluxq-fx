import argparse, hashlib, json, math, random, re
from pathlib import Path

import numpy as np
from pypdf import PdfReader

def clean(text):
    text = text.replace("\x00", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text

def read_pdf(path):
    reader = PdfReader(str(path))
    pages = []
    for i, page in enumerate(reader.pages, start=1):
        try:
            t = clean(page.extract_text() or "")
        except Exception:
            t = ""
        if t:
            pages.append({"page": i, "text": t})
    return pages

def chunk_text(text, max_chars=1200, overlap=200):
    words = text.split()
    chunks, cur, cur_len = [], [], 0
    for w in words:
        cur.append(w)
        cur_len += len(w) + 1
        if cur_len >= max_chars:
            chunk = " ".join(cur).strip()
            if chunk:
                chunks.append(chunk)
            tail = " ".join(cur).split()
            keep = []
            total = 0
            for tw in reversed(tail):
                total += len(tw) + 1
                keep.append(tw)
                if total >= overlap:
                    break
            cur = list(reversed(keep))
            cur_len = sum(len(w) + 1 for w in cur)
    last = " ".join(cur).strip()
    if last:
        chunks.append(last)
    return chunks

def embed(text, dim=384):
    v = np.zeros(dim, dtype=np.float32)
    tokens = re.findall(r"[a-zA-Z0-9_]+", text.lower())
    if not tokens:
        return v
    for i, tok in enumerate(tokens):
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        idx = h % dim
        sign = 1.0 if ((h >> 1) & 1) == 0 else -1.0
        v[idx] += sign
        if i + 1 < len(tokens):
            bg = tok + "_" + tokens[i + 1]
            h2 = int(hashlib.md5(bg.encode()).hexdigest(), 16)
            v[h2 % dim] += 0.5 * (1.0 if ((h2 >> 1) & 1) == 0 else -1.0)
    norm = float(np.linalg.norm(v))
    if norm > 0:
        v /= norm
    return v

def split_docs(docs, seed=42):
    names = sorted(docs.keys())
    rnd = random.Random(seed)
    rnd.shuffle(names)
    n = len(names)
    n_train = max(1, int(n * 0.8))
    n_val = max(1, int(n * 0.1))
    train = set(names[:n_train])
    val = set(names[n_train:n_train + n_val])
    test = set(names[n_train + n_val:])
    if not test and len(val) > 1:
        moved = next(iter(val)); val.remove(moved); test.add(moved)
    return train, val, test

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="/Users/richardmlambuzi/Documents/03_Projects/PDF")
    ap.add_argument("--out", default="/Users/richardmlambuzi/Documents/03_Projects/fluxq-fx/data/fx_training")
    ap.add_argument("--dim", type=int, default=384)
    ap.add_argument("--max-chars", type=int, default=1200)
    args = ap.parse_args()

    inp = Path(args.input)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    files = sorted([p for p in inp.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"])
    docs = {p.name: p for p in files}
    train_docs, val_docs, test_docs = split_docs(docs)

    manifest = {"input": str(inp), "docs": [], "counts": {}}
    splits = {"train": [], "val": [], "test": []}
    for name, path in docs.items():
        split = "train" if name in train_docs else "val" if name in val_docs else "test"
        pages = read_pdf(path)
        all_text = " ".join(p["text"] for p in pages)
        chunks = chunk_text(all_text, max_chars=args.max_chars)
        doc_id = hashlib.sha1(name.encode()).hexdigest()[:12]
        manifest["docs"].append({"doc_id": doc_id, "name": name, "split": split, "pages": len(pages), "chunks": len(chunks)})
        for i, chunk in enumerate(chunks):
            rec = {"id": f"{doc_id}-{i}", "doc_id": doc_id, "source": name, "split": split, "chunk_index": i, "text": chunk}
            splits[split].append(rec)

    if not splits["val"] and len(splits["train"]) > 20:
        take = max(10, int(len(splits["train"]) * 0.1))
        splits["val"] = splits["train"][-take:]
        splits["train"] = splits["train"][:-take]
    if not splits["test"] and len(splits["train"]) > 20:
        take = max(10, int(len(splits["train"]) * 0.1))
        splits["test"] = splits["train"][-take:]
        splits["train"] = splits["train"][:-take]
    for split, rows in splits.items():
        jsonl = out / f"{split}.jsonl"
        emb_path = out / f"{split}_embeddings.npy"
        meta_path = out / f"{split}_ids.json"
        with jsonl.open("w") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        mat = np.stack([embed(r["text"], dim=args.dim) for r in rows]) if rows else np.zeros((0, args.dim), dtype=np.float32)
        np.save(emb_path, mat)
        meta_path.write_text(json.dumps([r["id"] for r in rows]))
        manifest["counts"][split] = {"rows": len(rows), "embedding_shape": list(mat.shape)}

    manifest["dim"] = args.dim
    manifest["embedding_type"] = "hashed-bow-numpy-v1"
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest["counts"], indent=2))

if __name__ == "__main__":
    main()
