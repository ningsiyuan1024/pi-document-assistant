"""Local CLS-pooled BGE encoder. Both tokenizer and graph must already be on disk."""
from pathlib import Path

import numpy as np


class LocalBgeEncoder:
    dimension = 512
    query_prefix = "为这个句子生成表示以用于检索相关文章："

    def __init__(self, directory: Path) -> None:
        graph = directory / "model.onnx"
        tokenizer = directory / "tokenizer.json"
        if not graph.is_file() or not tokenizer.is_file():
            raise ValueError(f"Expected model.onnx and tokenizer.json in {directory}")
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise RuntimeError("Install wenshu-backend[onnx] for local BGE retrieval") from exc

        self.tokenizer = Tokenizer.from_file(str(tokenizer))
        self.tokenizer.enable_truncation(max_length=256)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(graph), sess_options=options, providers=["CPUExecutionProvider"])
        self.inputs = {item.name for item in self.session.get_inputs()}
        output = self.session.get_outputs()[0]
        if (self.inputs != {"input_ids", "attention_mask", "token_type_ids"}
                or len(output.shape) != 3 or output.shape[-1] != self.dimension):
            raise ValueError("Expected the BGE-small-zh-v1.5 token embedding graph (512 dimensions)")
        self.output = output.name

    def embed(self, texts: list[str]) -> list[list[float]]:
        result = []
        for start in range(0, len(texts), 8):
            batch = self.tokenizer.encode_batch(texts[start:start + 8])
            inputs = {
                "input_ids": np.asarray([row.ids for row in batch], dtype=np.int64),
                "attention_mask": np.asarray([row.attention_mask for row in batch], dtype=np.int64),
                "token_type_ids": np.asarray([row.type_ids for row in batch], dtype=np.int64),
            }
            vectors = self.session.run([self.output], inputs)[0][:, 0, :]
            norms = np.linalg.norm(vectors, axis=1, keepdims=True)
            if not np.all(np.isfinite(norms) & (norms > 0)):
                raise ValueError("Local encoder returned an invalid embedding")
            result.extend((vectors / norms).tolist())
        return result
