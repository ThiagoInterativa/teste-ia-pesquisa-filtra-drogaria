import json
import re
import sqlite3
import time
import unicodedata
import pandas as pd
import requests
import streamlit as st
from google import genai

DB_PATH = "drogarias.db"

COORDENADAS_CIDADES = {
    "guarulhos": (-23.4543, -46.5337),
    "sao paulo": (-23.5505, -46.6333),
    "campinas": (-22.9099, -47.0626),
}

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]

HEADERS = {
    "User-Agent": "assistente-drogarias-br/1.3 (contato@seudominio.com.br)",
    "Accept": "application/json, text/plain;q=0.9,*/*;q=0.8",
}


def _normalizar_cidade(nome: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", nome or "")
    sem_acento = "".join(c for c in sem_acento if not unicodedata.combining(c))
    return " ".join(sem_acento.lower().strip().split())


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS drogarias (
            id INTEGER PRIMARY KEY,
            nome TEXT,
            endereco TEXT,
            cidade TEXT,
            uf TEXT,
            lat REAL,
            lng REAL,
            telefone TEXT,
            horario TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_drogarias_cidade_uf ON drogarias (cidade, uf)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_drogarias_coords ON drogarias (lat, lng)"
    )
    conn.commit()
    return conn


def extrair_telefone(tags: dict) -> str:
    chaves = (
        "phone",
        "contact:phone",
        "mobile",
        "contact:mobile",
        "contact:whatsapp",
        "whatsapp",
    )
    encontrados: list[str] = []
    for k in chaves:
        val = tags.get(k)
        if val:
            for parte in re.split(r"[;,/]", str(val)):
                limpo = parte.strip()
                if limpo and limpo not in encontrados:
                    encontrados.append(limpo)
    return " / ".join(encontrados) if encontrados else "Não informado"


def _consultar_overpass(query: str) -> tuple[dict | None, list[str]]:
    erros: list[str] = []
    for tentativa, url in enumerate(OVERPASS_ENDPOINTS, start=1):
        try:
            resp = requests.post(
                url,
                data={"data": query},
                headers=HEADERS,
                timeout=(6, 28),
            )
            trecho = (resp.text or "").strip()[:140].replace("\n", " ")
            if resp.status_code in (429, 502, 503, 504):
                erros.append(f"{url} -> HTTP {resp.status_code}: {trecho}")
                time.sleep(1.5 * tentativa)
                continue
            resp.raise_for_status()

            try:
                payload = resp.json()
            except ValueError as exc:
                erros.append(f"{url} -> JSON inválido ({exc}): {trecho}")
                time.sleep(1.0)
                continue

            if isinstance(payload, dict) and payload.get("elements"):
                return payload, erros
            erros.append(f"{url} -> 0 elementos")
        except Exception as exc:
            erros.append(f"{url} -> {type(exc).__name__}: {exc}")
        time.sleep(1.0)
    return None, erros


def baixar_farmacias_osm_br(
    cidade: str,
    uf: str,
    bairro: str = "",
    lat: float | None = None,
    lng: float | None = None,
    raio_km: float = 3.0,
    apenas_com_telefone: bool = False,
) -> tuple[dict, list[str]]:
    cidade_limpa = cidade.strip().replace('"', "")
    bairro_limpo = bairro.strip().replace('"', "")
    filtro_fone = (
        '["phone"~".",i]'
        if not apenas_com_telefone
        else '(if:t["phone"] != "" || t["contact:phone"] != "" || t["contact:whatsapp"] != "")'
    )

    queries: list[str] = []

    if lat is not None and lng is not None:
        raio_m = int(max(500, min(raio_km * 1000, 10000)))
        if apenas_com_telefone:
            queries.append(
                f"""
                [out:json][timeout:25];
                (
                  nwr["amenity"="pharmacy"]["phone"](around:{raio_m},{lat},{lng});
                  nwr["amenity"="pharmacy"]["contact:phone"](around:{raio_m},{lat},{lng});
                  nwr["amenity"="pharmacy"]["contact:whatsapp"](around:{raio_m},{lat},{lng});
                );
                out center;
                """
            )
        queries.append(
            f"""
            [out:json][timeout:25];
            nwr["amenity"="pharmacy"](around:{raio_m},{lat},{lng});
            out center;
            """
        )
    else:
        _ = filtro_fone
        if bairro_limpo:
            queries.append(
                f"""
                [out:json][timeout:30];
                area["name"="{cidade_limpa}"]["boundary"="administrative"]["admin_level"~"8|9"]->.cidade;
                (
                  area(area.cidade)["name"~"{bairro_limpo}",i]->.bairro;
                  nwr(area.bairro)["amenity"="pharmacy"];
                  nwr(area.cidade)["amenity"="pharmacy"]["addr:suburb"~"{bairro_limpo}",i];
                  nwr(area.cidade)["amenity"="pharmacy"]["addr:neighbourhood"~"{bairro_limpo}",i];
                );
                out center;
                """
            )
        queries.append(
            f"""
            [out:json][timeout:30];
            area["name"="{cidade_limpa}"]["boundary"="administrative"]["admin_level"~"8|9"]->.a;
            nwr(area.a)["amenity"="pharmacy"];
            out center;
            """
        )

    logs: list[str] = []
    for q in queries:
        payload, erros = _consultar_overpass(q)
        logs.extend(erros)
        if payload:
            return payload, logs

    raise RuntimeError(
        f"OSM/Overpass indisponível para {cidade_limpa}/{uf.strip().upper()}:\n"
        + "\n".join(logs[-6:])
    )


def salvar_no_banco(dados: dict, cidade: str, uf: str, bairro: str = "") -> int:
    conn = get_conn()
    salvos = 0
    bairro_limpo = bairro.strip()
    with conn:
        for item in dados.get("elements", []):
            tags = item.get("tags", {}) or {}
            center = item.get("center") or {}
            lat = item.get("lat") if item.get("lat") is not None else center.get("lat")
            lng = item.get("lon") if item.get("lon") is not None else center.get("lon")

            rua = tags.get("addr:street", "") or ""
            num = tags.get("addr:housenumber", "") or ""
            bairro_tag = (
                tags.get("addr:suburb", "")
                or tags.get("addr:neighbourhood", "")
                or bairro_limpo
                or ""
            )
            partes_end = [p for p in [f"{rua} {num}".strip(), bairro_tag] if p]
            endereco = (
                " - ".join(partes_end)
                if partes_end
                else (tags.get("addr:full", "") or "")
            )

            nome = tags.get("name") or "Farmácia sem nome"
            telefone = extrair_telefone(tags)
            horario = (
                tags.get("opening_hours")
                or tags.get("opening_hours:covid19")
                or "Não informado"
            )

            conn.execute(
                """
                INSERT OR REPLACE INTO drogarias
                (id, nome, endereco, cidade, uf, lat, lng, telefone, horario)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.get("id"),
                    nome,
                    endereco,
                    cidade.strip(),
                    uf.strip().upper(),
                    lat,
                    lng,
                    telefone,
                    horario,
                ),
            )
            salvos += 1
    conn.close()
    return salvos


def importar_df_no_banco(df: pd.DataFrame) -> int:
    conn = get_conn()
    salvos = 0
    with conn:
        for idx, row in df.iterrows():
            raw_id = row.get("id")
            rec_id = (
                int(raw_id) if pd.notna(raw_id) and str(raw_id).isdigit() else -(idx + 1)
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO drogarias
                (id, nome, endereco, cidade, uf, lat, lng, telefone, horario)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec_id,
                    str(row.get("nome") or "Farmácia sem nome"),
                    str(row.get("endereco") or ""),
                    str(row.get("cidade") or "").strip(),
                    str(row.get("uf") or "").strip().upper(),
                    float(row["lat"]) if pd.notna(row.get("lat")) else None,
                    float(row["lng"]) if pd.notna(row.get("lng")) else None,
                    str(row.get("telefone") or "Não informado"),
                    str(row.get("horario") or "Não informado"),
                ),
            )
            salvos += 1
    conn.close()
    return salvos


def filtrar_drogarias(
    cidade: str,
    uf: str,
    bairro: str = "",
    lat: float | None = None,
    lng: float | None = None,
    raio_km: float = 3.0,
    limite: int = 10,
    exigir_telefone: bool = False,
) -> list[tuple]:
    conn = get_conn()
    cidade_param = cidade.strip()
    uf_param = uf.strip().upper()
    bairro_param = bairro.strip()
    filtro_fone_sql = (
        " AND telefone IS NOT NULL AND telefone != '' AND telefone != 'Não informado'"
        if exigir_telefone
        else ""
    )
    filtro_bairro_sql = " AND LOWER(endereco) LIKE LOWER(?)" if bairro_param else ""

    if lat is not None and lng is not None:
        delta_deg = raio_km / 111.0
        delta_sq = delta_deg * delta_deg
        sql = f"""
            SELECT
                nome,
                endereco,
                telefone,
                horario,
                ROUND(SQRT((lat - ?) * (lat - ?) + (lng - ?) * (lng - ?)) * 111.0, 2) AS dist_km
            FROM drogarias
            WHERE lat IS NOT NULL
              AND lng IS NOT NULL
              AND LOWER(cidade) = LOWER(?)
              AND UPPER(uf) = ?
              AND ((lat - ?) * (lat - ?) + (lng - ?) * (lng - ?)) < ?
              {filtro_bairro_sql}
              {filtro_fone_sql}
            ORDER BY dist_km ASC
            LIMIT ?
        """
        params = [
            lat, lat, lng, lng,
            cidade_param, uf_param,
            lat, lat, lng, lng, delta_sq,
        ]
        if bairro_param:
            params.append(f"%{bairro_param}%")
        params.append(limite)
        rows = conn.execute(sql, tuple(params)).fetchall()
    elif bairro_param:
        sql = f"""
            SELECT nome, endereco, telefone, horario, NULL AS dist_km
            FROM drogarias
            WHERE LOWER(cidade) = LOWER(?)
              AND UPPER(uf) = ?
              AND LOWER(endereco) LIKE LOWER(?)
              {filtro_fone_sql}
            LIMIT ?
        """
        rows = conn.execute(
            sql, (cidade_param, uf_param, f"%{bairro_param}%", limite)
        ).fetchall()
    else:
        sql = f"""
            SELECT nome, endereco, telefone, horario, NULL AS dist_km
            FROM drogarias
            WHERE LOWER(cidade) = LOWER(?)
              AND UPPER(uf) = ?
              {filtro_fone_sql}
            LIMIT ?
        """
        rows = conn.execute(sql, (cidade_param, uf_param, limite)).fetchall()

    conn.close()
    return rows


def montar_recorte_e_prompt(pergunta: str, drogarias: list[tuple]) -> tuple[str, str]:
    if not drogarias:
        texto_drogarias = "Nenhuma drogaria encontrada com esse filtro no banco local."
    else:
        linhas = []
        for nome, endereco, telefone, horario, dist_km in drogarias:
            extra_dist = f" | ~{dist_km} km" if dist_km is not None else ""
            linhas.append(
                f"- {nome} | End: {endereco or 'Sem endereço'} | Tel: {telefone} | Horário: {horario}{extra_dist}"
            )
        texto_drogarias = "\n".join(linhas)

    prompt = f"""Você é um assistente de drogarias.
Use exclusivamente as drogarias listadas abaixo para responder ao usuário de forma curta, clara e direta. Se não houver opção adequada na lista, diga isso de forma objetiva.

Drogarias filtradas:
{texto_drogarias}

Pergunta do usuário: {pergunta}
"""
    return texto_drogarias, prompt


def chamar_gemini(prompt: str, modelo: str) -> str:
    api_key = st.secrets.get("GEMINI_API_KEY", "")
    if not api_key:
        raise ValueError(
            "Configure GEMINI_API_KEY em Settings > Secrets no Streamlit Cloud."
        )
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=modelo,
        contents=prompt,
    )
    return response.text or "Sem resposta gerada pelo modelo."


# --- Interface Streamlit ---
st.set_page_config(page_title="Drogarias: OSM + SQLite + IA", layout="wide")

try:
    get_conn()
except Exception as exc:
    st.error(f"Falha ao inicializar SQLite: {exc}")
    st.stop()

st.title("Fluxo de Drogarias: OpenStreetMap → SQLite → IA")

with st.sidebar:
    st.header("1. Coletar via OSM (Overpass)")
    cidade_setup = st.text_input("Cidade", value="Guarulhos")
    uf_setup = st.text_input("UF", value="SP", max_chars=2)
    bairro_setup = st.text_input("Bairro", value="")
    modo_coleta_osm = st.radio(
        "Modo de coleta no OSM",
        options=["Por raio (recomendado)", "Por bairro"],
        index=0,
    )
    usar_raio_coleta = modo_coleta_osm == "Por raio (recomendado)"

    cidade_norm = _normalizar_cidade(cidade_setup)
    if st.session_state.get("_ultima_cidade_coleta") != cidade_norm:
        st.session_state["_ultima_cidade_coleta"] = cidade_norm
        if cidade_norm in COORDENADAS_CIDADES:
            lat_padrao, lng_padrao = COORDENADAS_CIDADES[cidade_norm]
            st.session_state["lat_coleta"] = lat_padrao
            st.session_state["lng_coleta"] = lng_padrao
    st.session_state.setdefault("lat_coleta", -23.4543)
    st.session_state.setdefault("lng_coleta", -46.5337)

    lat_coleta = st.number_input("Latitude", format="%.6f", key="lat_coleta", disabled=not usar_raio_coleta)
    lng_coleta = st.number_input("Longitude", format="%.6f", key="lng_coleta", disabled=not usar_raio_coleta)
    raio_coleta = st.slider("Raio (km)", 1.0, 10.0, 3.0, 0.5, disabled=not usar_raio_coleta)
    apenas_fone_coleta = st.checkbox("Priorizar apenas com telefone no OSM", value=True)

    if st.button("Baixar do OSM e salvar", use_container_width=True):
        if not cidade_setup.strip() or not uf_setup.strip():
            st.warning("Informe cidade e UF.")
        elif not usar_raio_coleta and not bairro_setup.strip():
            st.warning("Informe o bairro para coletar por bairro.")
        else:
            with st.spinner("Consultando Overpass API..."):
                try:
                    dados, logs = baixar_farmacias_osm_br(
                        cidade=cidade_setup,
                        uf=uf_setup,
                        bairro=bairro_setup if not usar_raio_coleta else "",
                        lat=lat_coleta if usar_raio_coleta else None,
                        lng=lng_coleta if usar_raio_coleta else None,
                        raio_km=raio_coleta,
                        apenas_com_telefone=apenas_fone_coleta,
                    )
                    qtd = salvar_no_banco(dados, cidade_setup, uf_setup, bairro=bairro_setup)
                    st.success(f"{qtd} registros salvos em `{DB_PATH}`.")
                    if logs:
                        with st.expander("Logs de tentativas"):
                            st.code("\n".join(logs[-5:]))
                except Exception as e:
                    st.error(str(e))

    st.divider()
    st.subheader("Importar CSV/JSON")
    arquivo_up = st.file_uploader("Enviar (.csv ou .json)", type=["csv", "json"])
    if arquivo_up is not None and st.button("Importar arquivo", use_container_width=True):
        try:
            if arquivo_up.name.endswith(".csv"):
                df_up = pd.read_csv(arquivo_up)
            else:
                raw = json.load(arquivo_up)
                df_up = pd.DataFrame(raw.get("elements", raw) if isinstance(raw, dict) else raw)
            qtd_imp = importar_df_no_banco(df_up)
            st.success(f"{qtd_imp} registros importados.")
        except Exception as e:
            st.error(f"Erro ao importar: {e}")

    st.divider()
    modelo_ia = st.selectbox(
        "Modelo Gemini",
        options=["gemini-2.5-flash", "gemini-2.5-flash-lite"],
        index=0,
    )

    conn_info = get_conn()
    total_db = conn_info.execute("SELECT COUNT(*) FROM drogarias").fetchone()[0]
    com_fone_db = conn_info.execute(
        "SELECT COUNT(*) FROM drogarias WHERE telefone IS NOT NULL AND telefone != '' AND telefone != 'Não informado'"
    ).fetchone()[0]
    conn_info.close()
    st.metric("Total no banco", total_db)
    st.metric("Com telefone", com_fone_db)

st.subheader("2. Filtrar e Gerar Recorte")
col1, col2, col3 = st.columns(3)
with col1:
    cidade_filtro = st.text_input("Cidade do filtro", value=cidade_setup)
    uf_filtro = st.text_input("UF do filtro", value=uf_setup, max_chars=2)
with col2:
    bairro_filtro = st.text_input("Bairro / trecho do endereço", value=bairro_setup)
    limite_filtro = st.slider("Máximo de farmácias no recorte", 1, 20, 8)
with col3:
    exigir_fone_filtro = st.checkbox("Exigir telefone no recorte", value=True)
    usar_coords = st.checkbox("Filtrar por coordenadas")
    lat_filtro = st.number_input("Latitude", value=-23.4543, format="%.6f", disabled=not usar_coords)
    lng_filtro = st.number_input("Longitude", value=-46.5337, format="%.6f", disabled=not usar_coords)
    raio_filtro = st.slider("Raio (km)", 0.5, 15.0, 3.0, 0.5, disabled=not usar_coords)

pergunta_usuario = st.text_area(
    "Pergunta do usuário",
    value="Tem farmácia aberta agora ou por perto com telefone?",
    height=80,
)

if st.button("Filtrar e gerar saída para a IA", type="primary"):
    resultados = filtrar_drogarias(
        cidade=cidade_filtro,
        uf=uf_filtro,
        bairro=bairro_filtro,
        lat=lat_filtro if usar_coords else None,
        lng=lng_filtro if usar_coords else None,
        raio_km=raio_filtro,
        limite=limite_filtro,
        exigir_telefone=exigir_fone_filtro,
    )
    texto_recorte, prompt_final = montar_recorte_e_prompt(pergunta_usuario, resultados)
    st.session_state["ultimo_prompt"] = prompt_final
    st.session_state["ultimos_resultados"] = resultados

if "ultimo_prompt" in st.session_state:
    if st.session_state["ultimos_resultados"]:
        df_res = pd.DataFrame(
            st.session_state["ultimos_resultados"],
            columns=["Nome", "Endereço", "Telefone", "Horário", "Distância (km)"],
        )
        st.dataframe(df_res, hide_index=True, use_container_width=True)

    with st.expander("Ver prompt montado", expanded=True):
        st.code(st.session_state["ultimo_prompt"], language="text")

    if st.button("Enviar para a IA agora"):
        with st.spinner("Consultando Gemini..."):
            try:
                resposta = chamar_gemini(st.session_state["ultimo_prompt"], modelo_ia)
                st.markdown("### Resposta da IA")
                st.write(resposta)
            except Exception as e:
                st.error(str(e))
