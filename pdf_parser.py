import io
import re
import hashlib
from datetime import datetime
import numpy as np
from PIL import Image
import pypdf
from database import Transaction
from ofx_parser import auto_categorize, generate_transaction_hash

_ocr_engine = None

def get_ocr_engine():
    """Retorna uma instância singleton do RapidOCR se disponível."""
    global _ocr_engine
    if _ocr_engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
            _ocr_engine = RapidOCR()
        except Exception:
            _ocr_engine = False
    return _ocr_engine if _ocr_engine is not False else None

def parse_money(val_str: str) -> float:
    """Converte representação monetária brasileira (ex: 'R$ -1.234,56' ou '-1234.56') para float."""
    if not val_str:
        return 0.0
    cleaned = (
        val_str.replace("R$", "")
        .replace("\xa0", " ")
        .replace(" ", "")
        .replace(".", "")
        .replace(",", ".")
    )
    return float(cleaned)

def parse_caixa_value(val_str: str, indicator: str = "") -> float:
    """
    Converte representação monetária da Caixa (ex: '1.100,00 D', '4.665,20 C', '1,05D') para float com sinal correto.
    D = Débito (negativo)
    C = Crédito (positivo)
    """
    if not val_str:
        return 0.0
    s = (val_str + indicator).upper().strip()
    is_debit = s.endswith("D") or s.startswith("-") or "- " in s
    cleaned = re.sub(r"[R\$S\sDC\+\-]", "", s).replace(".", "").replace(",", ".")
    try:
        val = float(cleaned)
        return -val if is_debit and val > 0 else (val if not is_debit else -abs(val))
    except ValueError:
        return 0.0

def clean_caixa_historico(text: str) -> str:
    """Separa e normaliza termos comuns colados do OCR da Caixa."""
    corrections = {
        r"DEB\s*PIX\s*CHAVE": "DEB PIX CHAVE",
        r"CRED\s*PIX\s*CHAVE": "CRED PIX CHAVE",
        r"RECEBIMENTO\s*TED\s*SALARIO": "RECEBIMENTO TED SALARIO",
        r"DEBITO\s*PRESTACAO\s*HAB": "DEBITO PRESTACAO HAB",
        r"COBRANCA\s*DE\s*JUROS": "COBRANCA DE JUROS",
        r"DEBITO\s*DE\s*IOF": "DEBITO DE IOF",
        r"SALDO\s*DIA": "SALDO DIA",
        r"SALDO\s*ANTERIOR": "SALDO ANTERIOR",
    }
    cleaned = text.strip()
    for pat, repl in corrections.items():
        cleaned = re.sub(pat, repl, cleaned, flags=re.IGNORECASE)
    return " ".join(cleaned.split())

def parse_caixa_pdf_ocr(reader: pypdf.PdfReader, account_id: int) -> tuple[list[Transaction], float | None]:
    """
    Extrai transações e saldo final de extrato da Caixa em PDF composto por imagens (gerado pelo App/Web).
    Utiliza OCR (RapidOCR) com agrupamento inteligente por linhas horizontais e colunas.
    """
    engine = get_ocr_engine()
    if not engine:
        raise RuntimeError("RapidOCR não está disponível para processar extratos da Caixa baseados em imagem.")

    transactions: list[Transaction] = []
    ledger_balance: float | None = None

    for page in reader.pages:
        for img_obj in page.images:
            pil_img = Image.open(io.BytesIO(img_obj.data))
            w, h = pil_img.size
            # Redimensiona suavemente se for excessivamente grande, preservando legibilidade e agilizando o OCR
            max_w = 1400
            if w > max_w:
                new_h = int(h * (max_w / w))
                pil_img = pil_img.resize((max_w, new_h), Image.Resampling.LANCZOS)

            np_img = np.array(pil_img)
            ocr_result, _ = engine(np_img)
            if not ocr_result:
                continue

            # Mapeia caixas com coordenadas
            items = []
            for box, text, score in ocr_result:
                t = text.strip()
                if not t:
                    continue
                xs = [pt[0] for pt in box]
                ys = [pt[1] for pt in box]
                items.append({
                    "text": t,
                    "ymin": min(ys),
                    "ymax": max(ys),
                    "y": (min(ys) + max(ys)) / 2,
                    "xmin": min(xs),
                    "xmax": max(xs),
                })

            # Agrupa em linhas horizontais por proximidade do eixo Y
            lines = []
            for it in sorted(items, key=lambda x: x["ymin"]):
                placed = False
                for line in lines:
                    if abs(line["y"] - it["y"]) < 22:
                        line["items"].append(it)
                        line["y"] = sum(x["y"] for x in line["items"]) / len(line["items"])
                        placed = True
                        break
                if not placed:
                    lines.append({"y": it["y"], "items": [it]})

            lines.sort(key=lambda l: l["y"])

            for l in lines:
                l["items"].sort(key=lambda it: it["xmin"])
                texts = [it["text"] for it in l["items"]]
                line_full = " ".join(texts)

                # Verifica se a linha começa com data DD/MM/AAAA
                date_match = re.match(r"^(\d{2}/\d{2}/\d{4})(?:\s*-\s*(\d{2}:\d{2}:\d{2}))?", texts[0])
                if not date_match:
                    continue

                date_str = date_match.group(1)
                time_str = date_match.group(2)
                try:
                    if time_str:
                        tx_date = datetime.strptime(f"{date_str} {time_str}", "%d/%m/%Y %H:%M:%S")
                    else:
                        tx_date = datetime.strptime(date_str, "%d/%m/%Y")
                except ValueError:
                    continue

                row_tokens = texts[1:]
                if not row_tokens:
                    continue

                # Número do documento (geralmente 4 a 8 dígitos)
                nr_doc = None
                if re.match(r"^\d{4,8}$", row_tokens[0]):
                    nr_doc = row_tokens[0]
                    row_tokens = row_tokens[1:]

                # Índices dos tokens que contêm valores monetários (terminados em D ou C)
                val_indices = [
                    i for i, t in enumerate(row_tokens)
                    if re.search(r"[\d\.,]+\s*[CD]", t, re.IGNORECASE)
                ]

                saldo_val = None
                amount_val = None

                if len(val_indices) >= 2:
                    saldo_idx = val_indices[-1]
                    valor_idx = val_indices[-2]
                    amount_val = parse_caixa_value(row_tokens[valor_idx])
                    saldo_val = parse_caixa_value(row_tokens[saldo_idx])
                    middle_tokens = row_tokens[:valor_idx]
                elif len(val_indices) == 1:
                    valor_idx = val_indices[0]
                    amount_val = parse_caixa_value(row_tokens[valor_idx])
                    middle_tokens = row_tokens[:valor_idx]
                else:
                    continue

                # O primeiro saldo encontrado em extratos ordenados do mais recente é o saldo final do extrato
                if ledger_balance is None and saldo_val is not None:
                    ledger_balance = saldo_val

                # Extrai Histórico, Favorecido e CPF
                historico = ""
                favorecido = ""
                non_cpf_tokens = []
                for t in middle_tokens:
                    if re.search(r"\*{2,}|(?:\d{3}\.){2}\d{3}-\d{2}", t):
                        pass
                    else:
                        non_cpf_tokens.append(t)

                if non_cpf_tokens:
                    historico = clean_caixa_historico(non_cpf_tokens[0])
                    if len(non_cpf_tokens) > 1:
                        favorecido = " ".join(non_cpf_tokens[1:]).strip()

                if not historico and "SALDO DIA" in line_full.upper():
                    historico = "SALDO DIA"

                # Linha informativa de saldo diário ou valor zerado não é transação
                if "SALDO DIA" in historico.upper() or amount_val == 0.0:
                    continue

                description = f"{historico} - {favorecido}" if favorecido else historico
                description = " ".join(description.split())
                if not description:
                    description = "Transação Caixa"

                desc_upper = description.upper()
                if "PIX" in desc_upper:
                    tx_type = "PIX_RECEBIDO" if amount_val > 0 else "PIX_ENVIADO"
                else:
                    tx_type = "CREDIT" if amount_val > 0 else "DEBIT"

                category = auto_categorize(description, amount_val)
                fitid = nr_doc if nr_doc and nr_doc != "000000" else None

                tx_hash = generate_transaction_hash(
                    account_id=account_id,
                    date=tx_date,
                    amount=amount_val,
                    description=description,
                    fitid=fitid or ""
                )

                db_tx = Transaction(
                    account_id=account_id,
                    date=tx_date,
                    description=description,
                    amount=amount_val,
                    transaction_type=tx_type,
                    category=category,
                    fitid=fitid,
                    hash=tx_hash
                )
                transactions.append(db_tx)

    return transactions, ledger_balance

def parse_caixa_pdf_text(full_text: str, account_id: int) -> tuple[list[Transaction], float | None]:
    """
    Extrai transações e saldo final de extrato da Caixa em PDF textual tradicional.
    """
    lines = full_text.splitlines()
    transactions: list[Transaction] = []
    ledger_balance: float | None = None

    for line in lines:
        line_s = line.strip()
        if not line_s:
            continue

        # Procura data DD/MM/AAAA (com ou sem hora)
        date_match = re.search(r"\b(\d{2}/\d{2}/\d{4})(?:\s*-\s*(\d{2}:\d{2}:\d{2}))?\b", line_s)
        if not date_match:
            continue

        val_matches = list(re.finditer(r"([+-]?[\d\.,]+)\s*([CD])\b", line_s, re.IGNORECASE))
        if not val_matches:
            continue

        date_str = date_match.group(1)
        time_str = date_match.group(2)
        try:
            if time_str:
                tx_date = datetime.strptime(f"{date_str} {time_str}", "%d/%m/%Y %H:%M:%S")
            else:
                tx_date = datetime.strptime(date_str, "%d/%m/%Y")
        except ValueError:
            continue

        saldo_val = None
        if len(val_matches) >= 2:
            amount_val = parse_caixa_value(val_matches[-2].group(1), val_matches[-2].group(2))
            saldo_val = parse_caixa_value(val_matches[-1].group(1), val_matches[-1].group(2))
            content_end = val_matches[-2].start()
        else:
            amount_val = parse_caixa_value(val_matches[-1].group(1), val_matches[-1].group(2))
            content_end = val_matches[-1].start()

        if ledger_balance is None and saldo_val is not None:
            ledger_balance = saldo_val

        content = line_s[date_match.end():content_end].strip()
        content = re.sub(r"^-\s*", "", content).strip()

        # Documento
        doc_match = re.match(r"^(\d{4,8})\s+(.*)$", content)
        fitid = None
        if doc_match:
            nr_doc = doc_match.group(1)
            if nr_doc != "000000":
                fitid = nr_doc
            content = doc_match.group(2).strip()

        # Remove CPF se presente
        content = re.sub(r"\*{2,}[^\s]*|\b\d{3}\.\d{3}\.\d{3}-\d{2}\b", "", content).strip()

        # Separa histórico e favorecido quando aplicável
        content = clean_caixa_historico(content)
        split_match = re.match(
            r"^(DEB\s+PIX\s+CHAVE|CRED\s+PIX\s+CHAVE|RECEBIMENTO\s+TED\s+SALARIO|DEBITO\s+PRESTACAO\s+HAB|COBRANCA\s+DE\s+JUROS|DEBITO\s+DE\s+IOF)\s+(.+)$",
            content,
            re.IGNORECASE
        )
        if split_match:
            description = f"{split_match.group(1)} - {split_match.group(2)}"
        else:
            description = content

        description = " ".join(description.split())
        if not description:
            description = "Transação Caixa"

        if "SALDO DIA" in description.upper() or amount_val == 0.0:
            continue

        desc_upper = description.upper()
        if "PIX" in desc_upper:
            tx_type = "PIX_RECEBIDO" if amount_val > 0 else "PIX_ENVIADO"
        else:
            tx_type = "CREDIT" if amount_val > 0 else "DEBIT"

        category = auto_categorize(description, amount_val)

        tx_hash = generate_transaction_hash(
            account_id=account_id,
            date=tx_date,
            amount=amount_val,
            description=description,
            fitid=fitid or ""
        )

        db_tx = Transaction(
            account_id=account_id,
            date=tx_date,
            description=description,
            amount=amount_val,
            transaction_type=tx_type,
            category=category,
            fitid=fitid,
            hash=tx_hash
        )
        transactions.append(db_tx)

    return transactions, ledger_balance

def parse_mercadopago_pdf(full_text: str, account_id: int) -> tuple[list[Transaction], float | None]:
    """Extrai transações e saldo final de um extrato PDF do Mercado Pago."""
    # Saldo final do extrato
    final_match = re.search(r"Saldo\s+final:\s*R\$\s*([\d\.,\-]+)", full_text, re.IGNORECASE)
    ledger_balance = parse_money(final_match.group(1)) if final_match else None

    lines = full_text.splitlines()
    in_movimentos = False
    blocks: list[list[str]] = []
    current_block: list[str] = []

    for line in lines:
        if "DETALHE DOS MOVIMENTOS" in line:
            in_movimentos = True
            continue
        if not in_movimentos:
            continue
        if "Data de geração:" in line or "Você tem alguma dúvida?" in line:
            in_movimentos = False
            continue
        # Ignora rodapés de página como '1/5'
        if re.match(r"^\s*\d+/\d+\s*$", line):
            continue
        # Ignora cabeçalhos de coluna repetidos em quebras de página
        if "Data" in line and "Descrição" in line and "Valor" in line:
            continue

        if line.strip():
            current_block.append(line)
        else:
            if current_block:
                blocks.append(current_block)
                current_block = []

    if current_block:
        blocks.append(current_block)

    transactions: list[Transaction] = []

    for b in blocks:
        full_block_text = " \n ".join(b)

        # Procura data DD-MM-YYYY ou DD/MM/YYYY
        date_match = re.search(r"(\d{2}[-/]\d{2}[-/]\d{4})", full_block_text)
        if not date_match:
            continue

        date_str = date_match.group(1).replace("/", "-")
        try:
            tx_date = datetime.strptime(date_str, "%d-%m-%Y")
        except ValueError:
            continue

        # Procura valores monetários R$ ...
        val_matches = re.findall(r"R\$\s*([+-]?[\d\.,]+)", full_block_text)
        if not val_matches:
            continue

        amount = parse_money(val_matches[0])

        # Procura ID da operação (geralmente 10 a 16 dígitos)
        id_match = re.search(r"\b(\d{10,16})\b", full_block_text)
        fitid = id_match.group(1) if id_match else None

        # Monta a descrição limpa do bloco
        desc_parts = []
        for line in b:
            cleaned = re.sub(r"\b\d{2}[-/]\d{2}[-/]\d{4}\b", "", line)
            if fitid:
                cleaned = cleaned.replace(fitid, "")
            cleaned = re.sub(r"R\$\s*[+-]?[\d\.,]+", "", cleaned)
            cleaned = cleaned.strip()
            if cleaned:
                desc_parts.append(cleaned)

        description = " ".join(desc_parts)
        description = " ".join(description.split())
        if not description:
            description = "Transação Mercado Pago"

        # Tipo da transação
        desc_upper = description.upper()
        if "PIX" in desc_upper:
            tx_type = "PIX_RECEBIDO" if amount > 0 else "PIX_ENVIADO"
        else:
            tx_type = "CREDIT" if amount > 0 else "DEBIT"

        category = auto_categorize(description, amount)

        # Hash determinístico anti-duplicidade
        tx_hash = generate_transaction_hash(
            account_id=account_id,
            date=tx_date,
            amount=amount,
            description=description,
            fitid=fitid or ""
        )

        db_tx = Transaction(
            account_id=account_id,
            date=tx_date,
            description=description,
            amount=amount,
            transaction_type=tx_type,
            category=category,
            fitid=fitid,
            hash=tx_hash
        )
        transactions.append(db_tx)

    return transactions, ledger_balance

def parse_and_import_pdf(file_content: bytes, account_id: int) -> tuple[list[Transaction], float | None]:
    """
    Lê o conteúdo binário de um extrato bancário em PDF e retorna
    (lista de transações, saldo final).
    Suporta extratos em texto e em imagem (OCR) para Caixa, Mercado Pago e outros bancos.
    """
    pdf_file = io.BytesIO(file_content)
    reader = pypdf.PdfReader(pdf_file)

    full_text = ""
    has_images = False
    for page in reader.pages:
        text = page.extract_text(extraction_mode="layout") or page.extract_text() or ""
        full_text += text + "\n\n"
        if len(page.images) > 0:
            has_images = True

    # 1. Se for Mercado Pago textual
    if "Mercado Pago" in full_text or "DETALHE DOS MOVIMENTOS" in full_text:
        return parse_mercadopago_pdf(full_text, account_id)

    # 2. Se for Caixa textual
    if "CAIXA" in full_text and any(k in full_text for k in ["Extrato", "Lançamentos", "SALDO DIA", "SALDO ANTERIOR", "Data Mov."]):
        return parse_caixa_pdf_text(full_text, account_id)

    # 3. Se for PDF baseado em imagem (ou texto vazio/escasso) e tiver imagens
    if has_images and (len(full_text.strip()) < 100 or "CAIXA" in full_text):
        try:
            caixa_txs, caixa_bal = parse_caixa_pdf_ocr(reader, account_id)
            if caixa_txs:
                return caixa_txs, caixa_bal
        except Exception as e:
            # Se OCR falhar ou não detectar Caixa, continua para heurística genérica
            pass

    # 4. Heurística genérica para outros PDFs bancários tabulares textuais
    lines = full_text.splitlines()
    transactions: list[Transaction] = []
    ledger_balance = None

    for line in lines:
        # Tenta capturar saldo final se presente
        if not ledger_balance:
            bal_match = re.search(r"saldo\s+(?:atual|final|dispon[ií]vel)[:\s]+R?\$?\s*([+-]?[\d\.,]+)", line, re.IGNORECASE)
            if bal_match:
                try:
                    ledger_balance = parse_money(bal_match.group(1))
                except Exception:
                    pass

        # Linha com data DD/MM/AAAA ou DD-MM-AAAA
        date_match = re.search(r"\b(\d{2}[-/]\d{2}[-/]\d{2,4})\b", line)
        val_match = re.findall(r"R?\$?\s*([+-]?\d{1,3}(?:\.\d{3})*,\d{2})", line)
        if date_match and val_match:
            date_str = date_match.group(1).replace("/", "-")
            try:
                parts = date_str.split("-")
                if len(parts[2]) == 2:
                    parts[2] = f"20{parts[2]}"
                tx_date = datetime.strptime(f"{parts[0]}-{parts[1]}-{parts[2]}", "%d-%m-%Y")
            except ValueError:
                continue

            amount = parse_money(val_match[-1])
            # Se a linha contiver indicação de D/C ou débito
            if re.search(r"\b(?:D|DÉBITO|DEBITO|-)\b", line, re.IGNORECASE) and amount > 0:
                amount = -amount

            # Descrição é a linha sem data e valor
            desc = re.sub(r"\b\d{2}[-/]\d{2}[-/]\d{2,4}\b", "", line)
            desc = re.sub(r"R?\$?\s*[+-]?\d{1,3}(?:\.\d{3})*,\d{2}", "", desc)
            desc = " ".join(desc.split()).strip()
            if not desc:
                desc = "Transação Importada"

            desc_upper = desc.upper()
            if "PIX" in desc_upper:
                tx_type = "PIX_RECEBIDO" if amount > 0 else "PIX_ENVIADO"
            else:
                tx_type = "CREDIT" if amount > 0 else "DEBIT"

            category = auto_categorize(desc, amount)
            tx_hash = generate_transaction_hash(account_id, tx_date, amount, desc, "")

            db_tx = Transaction(
                account_id=account_id,
                date=tx_date,
                description=desc,
                amount=amount,
                transaction_type=tx_type,
                category=category,
                fitid=None,
                hash=tx_hash
            )
            transactions.append(db_tx)

    return transactions, ledger_balance
