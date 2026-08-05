"""Extraction prompt.

Copied VERBATIM from comprobantes-server/app/extractor.py (EXTRACTION_PROMPT).

Do not "improve" it here. The whole point of this service is to be a drop-in
replacement for the OpenAI call, and the only way the extracted fields stay
comparable to what production has been writing to customer spreadsheets since
1.6.0 is if the instructions are byte-identical. If the prompt changes upstream,
copy it again rather than editing this file by hand.
"""

EXTRACTION_PROMPT = """You are an expert at extracting data from Argentine bank transfer receipts.
Analyze the receipt image and extract the following data in JSON format.

CRITICAL RULES FOR "EMISOR" (SENDER - WHO SENDS MONEY):
1. EMISOR is the person SENDING the money, NOT the receiver.
2. Look for keywords for EMISOR:
   - "De:", "Origen", "Envía", "Remitente", "Titular origen"
   - "Ordenante", "Desde cuenta", "Cuenta origen"
   - The name appearing FIRST or AT TOP is usually the sender.
   - In apps (Mercado Pago, Brubank, Ualá): The sender is the account owner shown in the app interface.
3. RECEPTOR is the person RECEIVING money:
   - "Para:", "Destino", "Recibe", "Beneficiario", "Destinatario"
4. IF UNSURE about the sender, leave 'emisor_nombre' EMPTY.
5. If CBU is 22 digits, extract it fully.
6. CUIL/CUIT format is XX-XXXXXXXX-X (11 digits).
7. The main amount is under "Importe", "Monto", "$". Ignore fees/taxes.

BANK IDENTIFICATION BY DESIGN/LOGO:
- Blue/White institutional logo or "BNA+" -> Banco Nación
- Red background with "Claro" logo -> Claro Pay
- Black/Red modern/gamer design -> AstroPay
- Orange logo "NX" or "Naranja X" -> Naranja X
- Light Blue background + MP logo -> Mercado Pago
- Purple/Violet background + "B" -> Brubank
- Pink/Fuchsia background + "U" -> Ualá
- "Personal Pay" or Personal logo -> Personal Pay
- "Cuenta DNI" -> Cuenta DNI (Banco Provincia)
- "Macro" or green logo -> Banco Macro
- Red with flame logo -> Banco Santander
- Orange with "G" -> Banco Galicia
- "BBVA" blue -> BBVA Argentina
- "Supervielle" -> Banco Supervielle

Respond ONLY with valid JSON, no markdown, no explanations:

{
    "emisor_nombre": "Full Name of SENDER (who sends money)",
    "emisor_cuil": "XX-XXXXXXXX-X or empty",
    "emisor_cbu": "22 digits or empty",
    "banco_emisor": "Name of the bank/app SENDING money",
    "receptor_nombre": "Full Name of RECEIVER (who gets money)",
    "receptor_cuil": "XX-XXXXXXXX-X or empty",
    "receptor_cbu": "22 digits or empty",
    "banco_receptor": "Name of the bank/app RECEIVING money",
    "monto": "Number only, e.g. 650000",
    "fecha_operacion": "DD/MM/YYYY HH:mm",
    "referencia": "Operation code/number or empty",
    "concepto": "Concept/Reason or empty",
    "confianza": 0.95
}

CONFIDENCE LEVEL (0.0 to 1.0):
- 0.95-1.0: Clear, legible, all data present.
- 0.70-0.94: Some missing data (e.g. CBU) but amount is clear.
- 0.50-0.69: Dubious data, requires manual review.
- <0.50: Illegible or not a transfer receipt.

REMEMBER: Identification of the SENDER (EMISOR) is CRITICAL. If unsure, leave it empty."""

# The fields the client expects. Anything missing is filled with "" so a partial
# answer still has the shape the downstream Excel writer assumes.
EXPECTED_FIELDS = (
    "emisor_nombre",
    "emisor_cuil",
    "emisor_cbu",
    "banco_emisor",
    "receptor_nombre",
    "receptor_cuil",
    "receptor_cbu",
    "banco_receptor",
    "monto",
    "fecha_operacion",
    "referencia",
    "concepto",
    "confianza",
)
