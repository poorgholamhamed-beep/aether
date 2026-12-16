# P3 vector retrieval: pinned upstream artifacts

These upstream details were checked on 16 December 2026 for the optional local embedding path.

- **Model:** `sentence-transformers/all-MiniLM-L6-v2`, immutable Hugging Face revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. The official model card describes a 384-dimensional sentence/paragraph embedding space and lists Apache-2.0 licensing: <https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2>.
- **Machine-readable revision:** Hugging Face model metadata returned `sha=1110a243fdf4706b3f48f1d95db1a4f5529b4d41`, model id `sentence-transformers/all-MiniLM-L6-v2`, and Apache-2.0 metadata: <https://huggingface.co/api/models/sentence-transformers/all-MiniLM-L6-v2>.
- **Inference package:** PyPI reported `sentence-transformers` version `6.3.0` (Python `>=3.10`) on the package JSON endpoint: <https://pypi.org/pypi/sentence-transformers/json>. The optional dependency is pinned to that release and its Python dependencies are hash-locked in `backend/requirements-vector.lock`, constrained by the backend runtime lock.

The model artifact and inference stay local. The application imports/loads the encoder lazily, only when vector retrieval is explicitly enabled; the feature remains off by default. The advisor candidate is independent and remains inactive.
