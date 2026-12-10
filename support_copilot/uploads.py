from pathlib import PureWindowsPath

from langchain_core.documents import Document
from pypdf.errors import PyPdfError

from support_copilot.ingestion import chunk_documents, read_document

MAX_UPLOAD_BYTES = 10 * 1024**2
MAX_PDF_PAGES = 100
MAX_CHUNKS = 600


def validate_upload(name: str, data: bytes) -> str:
    filename = PureWindowsPath(name).name
    if not filename or len(filename) > 240 or any(ord(char) < 32 for char in filename):
        raise ValueError("Choose a file with a valid name of up to 240 characters.")
    if not data:
        raise ValueError("The uploaded file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Choose a file of 10 MB or less.")
    if PureWindowsPath(filename).suffix.lower() not in {".pdf", ".txt"}:
        raise ValueError("Choose a PDF or UTF-8 text file.")
    return filename


def prepare_upload(name: str, data: bytes) -> tuple[str, list[Document]]:
    filename = validate_upload(name, data)
    try:
        documents = read_document(filename, data, max_pdf_pages=MAX_PDF_PAGES)
    except UnicodeDecodeError as error:
        raise ValueError("Save the text file as UTF-8, then try again.") from error
    except PyPdfError as error:
        raise ValueError("This PDF could not be read.") from error

    chunks = chunk_documents(documents)
    if not chunks:
        raise ValueError("No selectable text was found.")
    if len(chunks) > MAX_CHUNKS:
        raise ValueError("This file contains too much text. Try uploading a shorter version.")
    return filename, chunks
