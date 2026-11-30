import io
import unittest
from datetime import datetime
from pdf_parser import (
    parse_money,
    parse_caixa_value,
    clean_caixa_historico,
    parse_caixa_pdf_text,
    parse_and_import_pdf
)

class TestPdfParser(unittest.TestCase):
    def test_parse_caixa_value(self):
        self.assertEqual(parse_caixa_value("1.100,00 D"), -1100.0)
        self.assertEqual(parse_caixa_value("3.000,00 D"), -3000.0)
        self.assertEqual(parse_caixa_value("4.665,20 C"), 4665.2)
        self.assertEqual(parse_caixa_value("0,00 C"), 0.0)
        self.assertEqual(parse_caixa_value("1,05D"), -1.05)
        self.assertEqual(parse_caixa_value("RS 529,94 C"), 529.94)
        self.assertEqual(parse_caixa_value("R$ 529,94 C"), 529.94)

    def test_clean_caixa_historico(self):
        self.assertEqual(clean_caixa_historico("DEBPIXCHAVE"), "DEB PIX CHAVE")
        self.assertEqual(clean_caixa_historico("RECEBIMENTOTEDSALARIO"), "RECEBIMENTO TED SALARIO")
        self.assertEqual(clean_caixa_historico("DEBITOPRESTACAOHAB"), "DEBITO PRESTACAO HAB")
        self.assertEqual(clean_caixa_historico("COBRANCADEJUROS"), "COBRANCA DE JUROS")
        self.assertEqual(clean_caixa_historico("DEBITO DEIOF"), "DEBITO DE IOF")

    def test_caixa_text_parser(self):
        sample_text = """
        CAIXA
        Extrato por período
        Cliente: TEST USER
        Conta: 0356 / 3701.000594580908-6
        Data Mov. Nr. Doc Histórico/Complemento Favorecido CPF/CNPJ Valor Saldo
        30/11/2026 - 00:00:00 000000 SALDO DIA 0,00 C 565,20 C
        30/11/2026 - 08:19:36 300819 DEB PIX CHAVE Dennis Rinaldim Ba ***.778.137*** 1.100,00 D 565,20 C
        30/11/2026 - 07:30:36 000341 RECEBIMENTO TED SALARIO Dennis Rinaldim Ba ***.778.137*** 4.665,20 C 4.665,20 C
        """
        txs, balance = parse_caixa_pdf_text(sample_text, account_id=3)
        self.assertEqual(balance, 565.20)
        self.assertEqual(len(txs), 2)
        self.assertEqual(txs[0].amount, -1100.0)
        self.assertEqual(txs[0].fitid, "300819")
        self.assertEqual(txs[0].transaction_type, "PIX_ENVIADO")
        self.assertEqual(txs[1].amount, 4665.20)
        self.assertEqual(txs[1].fitid, "000341")
        self.assertEqual(txs[1].transaction_type, "CREDIT")

    def test_caixa_ocr_sample_file(self):
        caixa_path = "/home/dennis/Documentos/extratos/Novembro/caixa/comprovante2026-11-30_090831.pdf"
        with open(caixa_path, "rb") as f:
            content = f.read()
        txs, balance = parse_and_import_pdf(content, account_id=3)
        self.assertEqual(balance, 565.20)
        self.assertEqual(len(txs), 9)
        # Check that hashes are all distinct
        hashes = {t.hash for t in txs}
        self.assertEqual(len(hashes), 9)

    def test_mercadopago_sample_file(self):
        mp_path = "/home/dennis/Documentos/extratos/mercadopago/37f1c9f3-c124-4883-91e6-84a846b98323.pdf"
        with open(mp_path, "rb") as f:
            content = f.read()
        txs, balance = parse_and_import_pdf(content, account_id=7)
        self.assertEqual(balance, 222.75)
        self.assertEqual(len(txs), 38)

if __name__ == "__main__":
    unittest.main()
