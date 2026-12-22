"""
agente_drogarias.py
Fluxo: Baixar (1x) → Salvar SQLite → Filtrar → Gerar prompt p/ IA
"""

import sqlite3
import requests
import json
import math
import os

# ─────────────────────────────────────────────
# CONFIGURAÇÃO
# ─────────────────────────────────────────────

DB_FILE = "drogarias.db"
OVERPASS_URL = "https://overpass.kumi.systems/api/interpreter"  # mirror mais estável
USER_AGENT = "agente-drogarias/1.0 (uso pessoal)"

# Cidades que você quer baixar (adicione as suas)
CIDADES = [
    ("São Paulo", "SP"),
    ("Campinas", "SP"),
    ("Guarulhos", "SP"),
]

# ─────────────────────────────────────────────
# ETAPA 1 — CRIAR TABELA
# ─────────────────────────────────────────────

def criar_banco():
    db = sqlite3.connect(DB_FILE)
    db.execute("""
        CREATE TABLE IF NOT EXISTS drogarias (
            id INTEGER PRIMARY KEY,
            nome TEXT,
            endereco TEXT,
            cidade TEXT,
            uf TEXT,
            bairro TEXT,
            lat REAL,
            lng REAL,
            telefone TEXT,
            horario TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_cidade ON drogarias(cidade)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_bairro ON drogarias(bairro)")
    db.commit()
    return db

# ─────────────────────────────────────────────
# ETAPA 2 — BAIXAR DO OVERPASS (roda 1x por cidade)
# ─────────────────────────────────────────────

def baixar_farmacias(cidade: str, uf: str) -> list:
    """Baixa farmácias de uma cidade via Overpass API."""
    query = f'''
    [out:json][timeout:90];
    area["name"="{cidade}"]["admin_level"="8"]["boundary"="administrative"]->.cidade;
    nwr(area.cidade)["amenity"="pharmacy"];
    out center tags;
    '''
    print(f"⏳ Baixando farmácias de {cidade}/{uf}...")
    r = requests.post(
        OVERPASS_URL,
        data={"data": query},
        headers={"User-Agent": USER_AGENT},
        timeout=120
    )
    r.raise_for_status()
    dados = r.json()
    elementos = dados.get("elements", [])
    print(f"✅ {len(elementos)} farmácias encontradas em {cidade}")
    return elementos

def salvar_no_banco(db, elementos: list, cidade: str, uf: str):
    """Salva os elementos OSM no SQLite."""
    for item in elementos:
        tags = item.get("tags", {})
        lat = item.get("lat") or item.get("center", {}).get("lat")
        lng = item.get("lon") or item.get("center", {}).get("lon")
        if not lat or not lng:
            continue

        endereco = ""
        rua = tags.get("addr:street", "")
        numero = tags.get("addr:housenumber", "")
        if rua:
            endereco = f"{rua} {numero}".strip()
        elif tags.get("addr:full", ""):
            endereco = tags["addr:full"]

        bairro = tags.get("addr:suburb", "") or tags.get("addr:neighbourhood", "") or ""

        db.execute("""
            INSERT OR REPLACE INTO drogarias
            (id, nome, endereco, cidade, uf, bairro, lat, lng, telefone, horario)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (
            item["id"],
            tags.get("name", "Sem nome"),
            endereco,
            cidade,
            uf,
            bairro,
            lat,
            lng,
            tags.get("phone", "") or tags.get("contact:phone", ""),
            tags.get("opening_hours", "")
        ))
    db.commit()

def baixar_tudo():
    """Baixa e salva todas as cidades configuradas."""
    db = criar_banco()
    for cidade, uf in CIDADES:
        try:
            elementos = baixar_farmacias(cidade, uf)
            salvar_no_banco(db, elementos, cidade, uf)
        except Exception as e:
            print(f"❌ Erro em {cidade}: {e}")
    db.close()
    print(f"\n📦 Banco salvo em {DB_FILE}")

# ─────────────────────────────────────────────
# ETAPA 3 — FILTRAR (a cada mensagem)
# ─────────────────────────────────────────────

def filtrar_por_cidade_bairro(cidade: str, bairro: str = None, limite: int = 10) -> list:
    """Filtra por cidade e/ou bairro."""
    db = sqlite3.connect(DB_FILE)
    if bairro:
        cur = db.execute("""
            SELECT nome, endereco, bairro, telefone, horario
            FROM drogarias
            WHERE cidade = ? AND (bairro LIKE ? OR endereco LIKE ?)
            LIMIT ?
        """, (cidade, f"%{bairro}%", f"%{bairro}%", limite))
    else:
        cur = db.execute("""
            SELECT nome, endereco, bairro, telefone, horario
            FROM drogarias
            WHERE cidade = ?
            LIMIT ?
        """, (cidade, limite))
    resultados = cur.fetchall()
    db.close()
    return resultados

def filtrar_por_coordenadas(lat: float, lng: float, raio_km: float = 3.0, limite: int = 10) -> list:
    """Filtra por distância (Haversine)."""
    db = sqlite3.connect(DB_FILE)
    # Filtro bruto por bounding box (aproximado) pra não varrer tudo
    delta_lat = raio_km / 111.0
    delta_lng = raio_km / (111.0 * math.cos(math.radians(lat)))

    cur = db.execute("""
        SELECT nome, endereco, bairro, telefone, horario, lat, lng
        FROM drogarias
        WHERE lat BETWEEN ? AND ? AND lng BETWEEN ? AND ?
    """, (lat - delta_lat, lat + delta_lat, lng - delta_lng, lng + delta_lng))

    resultados = []
    for row in cur.fetchall():
        dist = haversine(lat, lng, row[5], row[6])
        if dist <= raio_km:
            resultados.append((row[0], row[1], row[2], row[3], row[4], dist))
        if len(resultados) >= limite:
            break

    db.close()
    return resultados

def haversine(lat1, lng1, lat2, lng2) -> float:
    """Distância em km entre dois pontos."""
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (math.sin(dlat/2)**2 +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dlng/2)**2)
    return R * 2 * math.asin(math.sqrt(a))

# ─────────────────────────────────────────────
# ETAPA 4 — GERAR PROMPT PRONTO P/ IA
# ─────────────────────────────────────────────

def gerar_prompt(mensagem_usuario: str, resultados: list, contexto: str = "") -> str:
    """Monta o prompt final com os dados filtrados."""
    if not resultados:
        lista = "Nenhuma drogaria encontrada na região."
    else:
        linhas = []
        for i, d in enumerate(resultados, 1):
            nome, endereco, bairro, tel, horario = d[0], d[1], d[2], d[3], d[4]
            extra = ""
            if len(d) > 5 and d[5]:
                extra = f" ({d[5]:.1f} km)"
            linhas.append(f"{i}. {nome} | {endereco} | {bairro or 'Centro'} | Tel: {tel or 'N/D'} | {horario or 'N/D'}{extra}")
        lista = "\n".join(linhas)

    prompt = f"""Você é um assistente de drogarias/farmácias no Brasil.
Responda SEMPRE em português do Brasil, de forma curta e direta (máx. 3 frases).

Drogarias na região:
{lista}

{contexto}

Pergunta do usuário: "{mensagem_usuario}"

Responda apenas com a informação. Se não souber, diga que não tem essa informação."""
    return prompt

# ─────────────────────────────────────────────
# FUNÇÃO PRINCIPAL (chame esta a cada mensagem)
# ─────────────────────────────────────────────

def responder(
    mensagem: str,
    cidade: str,
    bairro: str = None,
    lat: float = None,
    lng: float = None,
    raio_km: float = 3.0
) -> str:
    """
    Recebe a mensagem do usuário + região, filtra e devolve o prompt pronto p/ IA.
    """
    if lat and lng:
        resultados = filtrar_por_coordenadas(lat, lng, raio_km)
    else:
        resultados = filtrar_por_cidade_bairro(cidade, bairro)

    contexto = f"Região: {bairro or 'Centro'}, {cidade}"
    prompt = gerar_prompt(mensagem, resultados, contexto)
    return prompt

# ─────────────────────────────────────────────
# EXECUÇÃO
# ─────────────────────────────────────────────

if __name__ == "__main__":

    # === PRIMEIRA VEZ: baixar dados ===
    if not os.path.exists(DB_FILE):
        baixar_tudo()
    else:
        print(f"📦 Banco já existe ({DB_FILE}). Pulando download.")
        # Para re-baixar, apague o arquivo ou mude CIDADES

    # === TESTE: simular uma pergunta ===
    print("\n" + "="*60)
    print("TESTE — Simulando pergunta do usuário")
    print("="*60)

    prompt = responder(
        mensagem="Tem farmácia aberta no Centro?",
        cidade="São Paulo",
        bairro="Centro"
    )

    print(f"\n📝 PROMPT GERADO ({len(prompt)} caracteres ≈ {len(prompt)//4} tokens):\n")
    print(prompt)
    print(f"\n{'='*60}")
    print("➡️  Copie este prompt e cole na API da IA (Claude, GPT, Gemini)")   
