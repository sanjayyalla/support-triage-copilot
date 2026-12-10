"""Turn uploaded text and PDF pages into LangChain documents."""

from io import BytesIO
from pathlib import Path

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pypdf import PdfReader

def read_document(source: str, data: bytes, *, max_pdf_pages: int | None = None) -> list[Document]:
    suffix = Path(source).suffix.lower()
    if suffix == ".txt":
        return [Document(page_content=data.decode("utf-8-sig"), metadata={"source": source})]
    if suffix == ".pdf":
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise ValueError("Remove the PDF password before uploading or indexing it.")
        if max_pdf_pages is not None and len(reader.pages) > max_pdf_pages:
            raise ValueError(f"Upload a PDF with {max_pdf_pages} pages or fewer.")
        return [
            Document(
                page_content=page.extract_text() or "",
                metadata={"source": source, "page": index},
            )
            for index, page in enumerate(reader.pages)
        ]
    raise ValueError("Choose a PDF or UTF-8 text file.")


def chunk_documents(documents: list[Document]) -> list[Document]:
    splitter = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=75)
    return splitter.split_documents(documents)
