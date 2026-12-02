"""Extract plain text from uploaded PDF, DOCX, or TXT resumes and work-history files."""

from __future__ import annotations

from pathlib import Path
import re


BR_STATES = {
    "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS",
    "MG", "PA", "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC",
    "SP", "SE", "TO",
}


def extract_contact_info_from_text(text: str) -> dict[str, str]:
    """
    Deterministically extract common contact & address details from CV text:
    full_name, email, phone, linkedin_url, address_street, address_number, city, state, country.
    Returns only fields that were confidently detected.
    """
    if not text:
        return {}

    result: dict[str, str] = {}
    header = text[:2200]
    lines = [ln.strip() for ln in header.splitlines() if ln.strip()]

    # 1. Email
    m_email = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", header)
    if m_email:
        result["email"] = m_email.group(0).strip()

    # 2. LinkedIn URL
    m_li = re.search(
        r"(?:https?://)?(?:www\.)?linkedin\.com/in/[A-Za-z0-9\-_%]+/?",
        header,
        flags=re.IGNORECASE,
    )
    if m_li:
        url = m_li.group(0).strip().rstrip(".,;)")
        if not url.lower().startswith("http"):
            url = "https://www." + re.sub(r"^www\.", "", url, flags=re.IGNORECASE)
        result["linkedin_url"] = url

    # 3. Phone (Brazilian +55 / (11) 9xxxx-xxxx or international +XX ...)
    phone_patterns = (
        r"(?:\+?55\s*)?(?:\(?\d{2}\)?[\s.\-]*)9?\d{4}[\s.\-]?\d{4}",
        r"\+\d{1,3}[\s.\-]?\(?\d{1,4}\)?[\s.\-]?\d{3,5}[\s.\-]?\d{3,5}",
    )
    for pat in phone_patterns:
        m_phone = re.search(pat, header)
        if m_phone:
            raw_p = m_phone.group(0).strip()
            digits = re.sub(r"\D", "", raw_p)
            if 10 <= len(digits) <= 15:
                result["phone"] = raw_p
                break

    # 4. Full Name (top 1-3 lines: 2-5 alphabetic words, no '@', no URLs, no digits)
    for ln in lines[:4]:
        if any(tok in ln.lower() for tok in ("@", "http", "linkedin", "curriculum", "currículo", "resume", "cv", "profile")):
            continue
        if re.search(r"\d", ln):
            continue
        words = [w for w in re.split(r"\s+", ln) if w]
        if 2 <= len(words) <= 5 and all(re.match(r"^[A-Za-zÀ-ÖØ-öø-ÿ'\-\.]+$", w) for w in words):
            result["full_name"] = " ".join(words)
            break

    # 5. Street Address + Number (PT & EN formats)
    # PT: "Rua Exemplo, 123" / "Av. Paulista, nº 1000" / "Alameda das Flores 45"
    m_pt_addr = re.search(
        r"\b((?:Rua|R\.|Avenida|Av\.|Alameda|Al\.|Travessa|Tv\.|Estrada|Est\.|Rodovia|Praça|Praca|Largo)\s+[A-Za-zÀ-ÖØ-öø-ÿ0-9\s\.\-]{3,60}?)(?:,\s*|\s+n[º°o\.]?\s*|\s+)(\d{1,6}[A-Za-z]?)\b",
        header,
        flags=re.IGNORECASE,
    )
    if m_pt_addr:
        result["address_street"] = m_pt_addr.group(1).strip(" ,.-")
        result["address_number"] = m_pt_addr.group(2).strip()
    else:
        # EN: "123 Main Street" / "450 Market St"
        m_en_addr = re.search(
            r"\b(\d{1,6}[A-Za-z]?)\s+([A-Za-z0-9\s\.\-]{2,50}?\s+(?:Street|St\.?|Avenue|Ave\.?|Road|Rd\.?|Boulevard|Blvd\.?|Drive|Dr\.?|Lane|Ln\.?))\b",
            header,
            flags=re.IGNORECASE,
        )
        if m_en_addr:
            result["address_number"] = m_en_addr.group(1).strip()
            result["address_street"] = m_en_addr.group(2).strip(" ,.-")

    # 6. City / State / Country (e.g. "São Paulo - SP", "São Paulo, SP, Brasil", "Campinas, SP")
    for ln in lines[:12]:
        m_br_loc = re.search(
            r"\b([A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ]+(?:\s+(?:de|da|do|das|dos|e|[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ]+)){0,3})\s*[-,/]\s*([A-Z]{2})\b",
            ln,
        )
        if m_br_loc and m_br_loc.group(2) in BR_STATES:
            city_cand = m_br_loc.group(1).strip()
            if city_cand.lower() not in ("cep", "tel", "cel", "cpf", "rg"):
                result["city"] = city_cand
                result["state"] = m_br_loc.group(2)
                result["country"] = "Brazil"
                break

    if "country" not in result:
        low_h = header.lower()
        if any(k in low_h for k in ("brasil", "brazil", "são paulo", "sao paulo", "rio de janeiro", "belo horizonte", "curitiba")):
            result["country"] = "Brazil"
        elif any(k in low_h for k in ("united states", "usa")):
            result["country"] = "United States"
        elif any(k in low_h for k in ("portugal", "lisboa", "lisbon")):
            result["country"] = "Portugal"
        elif any(k in low_h for k in ("italy", "italia", "milano", "roma")):
            result["country"] = "Italy"

    return result


def extract_text_from_file(file_path: Path) -> str:
    suffix = file_path.suffix.lower()
    if suffix == ".txt" or suffix == ".md":
        return file_path.read_text(encoding="utf-8", errors="ignore").strip()

    if suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(file_path))
        chunks = []
        for page in reader.pages:
            text = page.extract_text() or ""
            if text.strip():
                chunks.append(text.strip())
        return "\n\n".join(chunks).strip()

    if suffix == ".docx":
        from docx import Document

        doc = Document(str(file_path))
        lines = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    lines.append(" | ".join(cells))
        return "\n".join(lines).strip()

    raise ValueError(f"Unsupported file type: {suffix}. Use PDF, DOCX, TXT, or MD.")
