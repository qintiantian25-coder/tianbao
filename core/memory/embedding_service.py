"""Local embedding service for TianBao long-term memory.

The default model is Qwen/Qwen3-Embedding-0.6B.  Torch/transformers are
imported only when ``load()`` is called so the rest of the project can import
this module without the optional inference dependencies.

No text is sent to a cloud API.  Documents are embedded as-is; queries are
prefixed with a configurable retrieval instruction, matching Qwen3-Embedding's
official usage.
"""

from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional, Protocol, Sequence, runtime_checkable

DEFAULT_MODEL_NAME = "Qwen/Qwen3-Embedding-0.6B"
DEFAULT_QUERY_INSTRUCTION = (
    "Given a Chinese personal memory query, retrieve relevant personal "
    "memories that answer the query"
)
DEFAULT_MAX_LENGTH = 512
DEFAULT_BATCH_SIZE = 8


class EmbeddingServiceError(RuntimeError):
    """Base class for embedding failures."""


class EmbeddingDependencyError(EmbeddingServiceError):
    """Optional torch/transformers dependencies are unavailable."""


class EmbeddingModelError(EmbeddingServiceError):
    """The model could not be loaded or is unusable."""


class EmbeddingVectorError(EmbeddingServiceError):
    """A model produced an invalid vector."""


@dataclass(frozen=True)
class EmbeddingModelInfo:
    model_name: str
    dimension: int
    device: str
    dtype: str
    max_length: int
    normalize: bool
    query_instruction: Optional[str]
    load_seconds: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class EmbeddingService(Protocol):
    @property
    def dimension(self) -> int:
        ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        ...

    def embed_query(self, text: str) -> list[float]:
        ...

    def info(self) -> dict[str, Any]:
        ...


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class Qwen3EmbeddingService:
    """Lazy local Qwen3-Embedding model with normalized vectors."""

    def __init__(
        self,
        model_name_or_path: str = DEFAULT_MODEL_NAME,
        *,
        device: str = "cpu",
        max_length: int = DEFAULT_MAX_LENGTH,
        batch_size: int = DEFAULT_BATCH_SIZE,
        normalize: bool = True,
        query_instruction: Optional[str] = DEFAULT_QUERY_INSTRUCTION,
        dtype: str = "auto",
        local_files_only: bool = False,
        cache_dir: Optional[str] = None,
        trust_remote_code: bool = False,
        load_on_init: bool = False,
    ) -> None:
        if not isinstance(model_name_or_path, str) or not model_name_or_path.strip():
            raise ValueError("model_name_or_path must be a non-empty string")
        if type(max_length) is not int or max_length < 8:
            raise ValueError("max_length must be an integer >= 8")
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        if type(normalize) is not bool:
            raise ValueError("normalize must be a boolean")
        if query_instruction is not None and not isinstance(query_instruction, str):
            raise ValueError("query_instruction must be a string or None")
        if dtype not in {"auto", "float32", "float16", "bfloat16"}:
            raise ValueError("dtype must be auto/float32/float16/bfloat16")
        if not isinstance(device, str):
            raise TypeError("device must be a string")
        if not device.strip():
            raise ValueError("device must be a non-empty string")

        self.model_name_or_path = model_name_or_path.strip()
        self.device = device.strip()
        self.max_length = max_length
        self.batch_size = batch_size
        self.normalize = normalize
        self.query_instruction = (
            query_instruction.strip()
            if isinstance(query_instruction, str) and query_instruction.strip()
            else None
        )
        self.dtype = dtype
        self.local_files_only = bool(local_files_only)
        self.cache_dir = str(Path(cache_dir).expanduser()) if cache_dir else None
        self.trust_remote_code = bool(trust_remote_code)

        self._model: Any = None
        self._tokenizer: Any = None
        self._torch: Any = None
        self._torch_dtype: Any = None
        self._dimension: Optional[int] = None
        self._resolved_device = self.device
        self._load_seconds = 0.0
        self._load_lock = threading.RLock()
        self._inference_lock = threading.RLock()

        if load_on_init:
            self.load()

    @classmethod
    def from_env(
        cls,
        **overrides: Any,
    ) -> "Qwen3EmbeddingService":
        """Create from TIANBAO_EMBEDDING_* environment variables.

        Defaults to CPU to avoid competing with existing GPU services.  Set
        TIANBAO_EMBEDDING_DEVICE=cuda:0 explicitly after checking free VRAM.
        """

        model = os.environ.get("TIANBAO_EMBEDDING_MODEL", DEFAULT_MODEL_NAME)
        device = os.environ.get("TIANBAO_EMBEDDING_DEVICE", "cpu")
        max_length = int(
            os.environ.get("TIANBAO_EMBEDDING_MAX_LENGTH", DEFAULT_MAX_LENGTH)
        )
        batch_size = int(
            os.environ.get("TIANBAO_EMBEDDING_BATCH_SIZE", DEFAULT_BATCH_SIZE)
        )
        dtype = os.environ.get("TIANBAO_EMBEDDING_DTYPE", "auto")
        local_only = _env_bool("TIANBAO_EMBEDDING_LOCAL_ONLY", False)
        cache_dir = os.environ.get("TIANBAO_EMBEDDING_CACHE_DIR") or None

        instruction: Optional[str]
        if "TIANBAO_EMBEDDING_QUERY_INSTRUCTION" in os.environ:
            instruction = os.environ["TIANBAO_EMBEDDING_QUERY_INSTRUCTION"]
        else:
            instruction = DEFAULT_QUERY_INSTRUCTION

        options: dict[str, Any] = {
            "model_name_or_path": model,
            "device": device,
            "max_length": max_length,
            "batch_size": batch_size,
            "dtype": dtype,
            "local_files_only": local_only,
            "cache_dir": cache_dir,
            "query_instruction": instruction,
        }
        options.update(overrides)
        return cls(**options)

    @property
    def is_loaded(self) -> bool:
        return self._model is not None and self._tokenizer is not None

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            self.load()
        return int(self._dimension)

    def _resolve_device(self, torch: Any) -> str:
        requested = self.device
        if requested == "auto":
            return "cuda" if torch.cuda.is_available() else "cpu"
        if requested.startswith("cuda"):
            if not torch.cuda.is_available():
                raise EmbeddingModelError(
                    "CUDA was requested but torch.cuda.is_available() is false"
                )
            return requested
        if requested == "mps" and not getattr(
            torch.backends, "mps", None
        ):
            raise EmbeddingModelError("MPS is not available")
        return requested

    def _resolve_dtype(self, torch: Any, device: str) -> Any:
        if self.dtype == "auto":
            return torch.float32 if device == "cpu" else torch.float16
        return getattr(torch, self.dtype)

    def load(self) -> "Qwen3EmbeddingService":
        """Load the tokenizer and model.  Safe to call repeatedly."""

        if self.is_loaded:
            return self

        with self._load_lock:
            if self.is_loaded:
                return self
            try:
                import torch
                from transformers import AutoModel, AutoTokenizer
            except Exception as exc:  # pragma: no cover - optional deps
                raise EmbeddingDependencyError(
                    "Qwen3 embedding requires torch and transformers; "
                    "install deploy/memory/requirements-vector.txt in the "
                    "dedicated vector-memory environment"
                ) from exc

            started = time.perf_counter()
            resolved_device = self._resolve_device(torch)
            dtype = self._resolve_dtype(torch, resolved_device)
            model_path = Path(self.model_name_or_path).expanduser()
            model_id = (
                str(model_path)
                if model_path.exists()
                else self.model_name_or_path
            )

            try:
                tokenizer = AutoTokenizer.from_pretrained(
                    model_id,
                    padding_side="left",
                    local_files_only=self.local_files_only,
                    cache_dir=self.cache_dir,
                    trust_remote_code=self.trust_remote_code,
                )
                model = AutoModel.from_pretrained(
                    model_id,
                    local_files_only=self.local_files_only,
                    cache_dir=self.cache_dir,
                    trust_remote_code=self.trust_remote_code,
                    torch_dtype=dtype,
                )
                model.to(resolved_device)
                model.eval()
                dimension = int(model.config.hidden_size)
            except Exception as exc:  # pragma: no cover - model/runtime
                raise EmbeddingModelError(
                    f"failed to load embedding model {self.model_name_or_path!r}: "
                    f"{type(exc).__name__}"
                ) from exc

            self._torch = torch
            self._torch_dtype = dtype
            self._tokenizer = tokenizer
            self._model = model
            self._dimension = dimension
            self._resolved_device = resolved_device
            self._load_seconds = time.perf_counter() - started
        return self

    @staticmethod
    def _last_token_pool(hidden: Any, attention_mask: Any, torch: Any) -> Any:
        left_padding = attention_mask[:, -1].sum() == attention_mask.shape[0]
        if left_padding:
            return hidden[:, -1]
        sequence_lengths = attention_mask.sum(dim=1) - 1
        batch_size = hidden.shape[0]
        return hidden[
            torch.arange(batch_size, device=hidden.device),
            sequence_lengths,
        ]

    def _validate_texts(self, texts: Sequence[str], *, field_name: str) -> list[str]:
        if isinstance(texts, (str, bytes)):
            raise TypeError(f"{field_name} must be a sequence of strings")
        cleaned: list[str] = []
        for text in texts:
            if not isinstance(text, str) or not text.strip():
                raise ValueError(f"{field_name} cannot contain blank text")
            cleaned.append(text)
        if not cleaned:
            raise ValueError(f"{field_name} must not be empty")
        return cleaned

    def _encode(
        self,
        texts: Sequence[str],
        *,
        is_query: bool,
    ) -> list[list[float]]:
        self.load()
        torch = self._torch
        model = self._model
        tokenizer = self._tokenizer
        if model is None or tokenizer is None:
            raise EmbeddingModelError("embedding model is not loaded")

        cleaned = self._validate_texts(
            texts, field_name="query" if is_query else "documents"
        )
        if is_query and self.query_instruction:
            cleaned = [
                f"Instruct: {self.query_instruction}\nQuery:{text}"
                for text in cleaned
            ]

        vectors: list[list[float]] = []
        with self._inference_lock:
            for start in range(0, len(cleaned), self.batch_size):
                batch = cleaned[start:start + self.batch_size]
                encoded = tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self.max_length,
                    return_tensors="pt",
                )
                encoded = {
                    key: value.to(self._resolved_device)
                    if hasattr(value, "to")
                    else value
                    for key, value in encoded.items()
                }
                with torch.inference_mode():
                    output = model(**encoded)
                hidden = output.last_hidden_state
                pooled = self._last_token_pool(
                    hidden, encoded["attention_mask"], torch
                )
                if self.normalize:
                    pooled = torch.nn.functional.normalize(
                        pooled, p=2, dim=1
                    )
                batch_vectors = pooled.detach().float().cpu().tolist()
                for vector in batch_vectors:
                    if len(vector) != self._dimension:
                        raise EmbeddingVectorError(
                            "model returned an unexpected vector dimension"
                        )
                    if not all(math.isfinite(float(value)) for value in vector):
                        raise EmbeddingVectorError(
                            "model returned a non-finite embedding"
                        )
                    vectors.append([float(value) for value in vector])
        return vectors

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self._encode(texts, is_query=False)

    def embed_query(self, text: str) -> list[float]:
        if not isinstance(text, str):
            raise TypeError("query must be a string")
        return self._encode([text], is_query=True)[0]

    def warmup(self) -> list[float]:
        return self.embed_query("主人喜欢什么？")

    def info(self) -> dict[str, Any]:
        if not self.is_loaded:
            dimension = 0
        else:
            dimension = int(self._dimension or 0)
        dtype = (
            str(self._torch_dtype).replace("torch.", "")
            if self._torch_dtype is not None
            else self.dtype
        )
        return EmbeddingModelInfo(
            model_name=self.model_name_or_path,
            dimension=dimension,
            device=self._resolved_device,
            dtype=dtype,
            max_length=self.max_length,
            normalize=self.normalize,
            query_instruction=self.query_instruction,
            load_seconds=round(self._load_seconds, 4),
        ).as_dict()

    def unload(self) -> None:
        """Release model references; primarily useful for tests/restarts."""

        with self._load_lock:
            self._model = None
            self._tokenizer = None
            self._dimension = None
            if self._torch is not None and self._resolved_device.startswith("cuda"):
                try:
                    self._torch.cuda.empty_cache()
                except Exception:
                    pass
            self._torch = None
            self._torch_dtype = None


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_MAX_LENGTH",
    "DEFAULT_MODEL_NAME",
    "DEFAULT_QUERY_INSTRUCTION",
    "EmbeddingDependencyError",
    "EmbeddingModelError",
    "EmbeddingModelInfo",
    "EmbeddingService",
    "EmbeddingServiceError",
    "EmbeddingVectorError",
    "Qwen3EmbeddingService",
]
