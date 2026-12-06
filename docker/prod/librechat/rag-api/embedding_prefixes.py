"""Run rag_api with EmbeddingGemma 2's task prefixes on every embedding.

EmbeddingGemma 2 is trained with short instruction prefixes, and its model
card says leaving them out "reduces precision": a search query is embedded
as "task: search result | query: <text>", a corpus passage as
"title: <title> | text: <text>" ("title: none" without one). rag_api sends
bare text through langchain_openai.OpenAIEmbeddings, so this wraps that
class and then runs upstream's main.py unchanged. Only the vectors change;
the chunks rag_api stores and returns are the original text.

Mounted read-only at /app/embedding_prefixes.py and started in place of
main.py (the compose file's `command:`). Fails at startup, not silently, if
langchain_openai stops routing queries through embed_documents.
"""

import inspect
import os
import runpy

from langchain_openai import OpenAIEmbeddings

QUERY_PREFIX = os.environ.get("EMBEDDINGS_QUERY_PREFIX", "task: search result | query: ")
DOCUMENT_PREFIX = os.environ.get("EMBEDDINGS_DOCUMENT_PREFIX", "title: none | text: ")

# The query wrappers call the original embed_documents (the patched one would
# add the document prefix as well), replacing upstream's embed_query outright.
# That is only safe while it is embed_documents([text])[0], so check.
for name, callee in (("embed_query", "embed_documents"), ("aembed_query", "aembed_documents")):
    if f"self.{callee}(" not in inspect.getsource(getattr(OpenAIEmbeddings, name)):
        raise RuntimeError(f"OpenAIEmbeddings.{name} no longer calls {callee}; update {__file__}")

_embed_documents = OpenAIEmbeddings.embed_documents
_aembed_documents = OpenAIEmbeddings.aembed_documents


def embed_documents(self, texts, *args, **kwargs):
    return _embed_documents(self, [DOCUMENT_PREFIX + t for t in texts], *args, **kwargs)


def embed_query(self, text, *args, **kwargs):
    return _embed_documents(self, [QUERY_PREFIX + text], *args, **kwargs)[0]


async def aembed_documents(self, texts, *args, **kwargs):
    return await _aembed_documents(self, [DOCUMENT_PREFIX + t for t in texts], *args, **kwargs)


async def aembed_query(self, text, *args, **kwargs):
    return (await _aembed_documents(self, [QUERY_PREFIX + text], *args, **kwargs))[0]


OpenAIEmbeddings.embed_documents = embed_documents
OpenAIEmbeddings.embed_query = embed_query
OpenAIEmbeddings.aembed_documents = aembed_documents
OpenAIEmbeddings.aembed_query = aembed_query

runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "main.py"), run_name="__main__")
