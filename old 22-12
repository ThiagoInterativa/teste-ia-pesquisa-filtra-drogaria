import sqlite3
import pandas as pd
import requests
import streamlit as st
from google import genai

DB_PATH = "drogarias.db"

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.openstreetmap.ru/api/interpreter",
]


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


def baixar_farmacias(cidade: str, uf: str) -> dict:
    cidade_limpa = cidade.strip().replace('"', "")
    query = f"""
    [out:json][timeout:90];
    area["name"="{cidade_limpa}"]["boundary"="administrative"]->.a;
    (
      node(area.a)["amenity"="pharmacy"];
      way(area.a)["amenity"="pharmacy"];
      relation(area.a)["amenity"="pharmacy"];
    );
    out center;
    """
    ultimo_erro = None
    for url in OVERPASS_ENDPOINTS:
        try:
            resp = requests.post(
                url,
                data={"data": query},
                headers={"User-Agent": "assistente-drogarias-streamlit/1.0"},
                timeout=95,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            ultimo_erro = exc
    raise RuntimeError(f"Falha ao consultar Overpass API: {ultimo_erro}")


def salvar_no_banco(dados: dict, cidade: str, uf: str) -> int:
    conn = get_conn()
    salvos = 0
    with conn:
        for item in dados.get("elements", []):
            tags = item.get("tags", {}) or {}
            center = item.get("center") or {}
            lat = item.get("lat") if item.get("lat") is not None else center.get("lat")
            lng = item.get("lon") if item.get("lon") is not None else center.get("lon")

            rua = tags.get("addr:street", "") or ""
            num = tags.get("addr:housenumber", "") or ""
            bairro = tags.get("addr:suburb", "") or tags.get("addr:neighbourhood", "") or ""
            partes_end = [p for p in [f"{rua} {num}".strip(), bairro] if p]
            endereco = " - ".join(partes_end) if partes_end else (tags.get("addr:full", "") or "")

            nome = tags.get("name") or "Farmácia sem nome"
            telefone = tags.get("phone") or tags.get("contact:phone") or "Não informado"
            horario = tags.get("opening_hours") or "Não informado"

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


def filtrar_drogarias(
    cidade: str,
    uf: str,
    bairro: str = "",
    lat: float | None = None,
    lng: float | None = None,
    raio_km: float = 3.0,
    limite: int = 10,
) -> list[tuple]:
    conn = get_conn()
    cidade_param = cidade.strip()
    uf_param = uf.strip().upper()

    if lat is not None and lng is not None:
        delta_deg = raio_km / 111.0
        delta_sq = delta_deg * delta_deg
        sql = """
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
            ORDER BY dist_km ASC
            LIMIT ?
        """
        params = (
            lat, lat, lng, lng,
            cidade_param, uf_param,
            lat, lat, lng, lng, delta_sq,
            limite,
        )
        rows = conn.execute(sql, params).fetchall()
    elif bairro.strip():
        sql = """
            SELECT nome, endereco, telefone, horario, NULL AS dist_km
            FROM drogarias
            WHERE LOWER(cidade) = LOWER(?)
              AND UPPER(uf) = ?
              AND LOWER(endereco) LIKE LOWER(?)
            LIMIT ?
        """
        rows = conn.execute(
            sql, (cidade_param, uf_param, f"%{bairro.strip()}%", limite)
        ).fetchall()
    else:
        sql = """
            SELECT nome, endereco, telefone, horario, NULL AS dist_km
            FROM drogarias
            WHERE LOWER(cidade) = LOWER(?)
              AND UPPER(uf) = ?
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
st.set_page_config(page_title="Drogarias: SQLite + Filtro + IA", layout="wide")
get_conn()

st.title("Fluxo de Drogarias: Banco Local → Filtro SQL → IA")
st.caption("Etapas iniciais para popular o SQLite, filtrar por região e enviar apenas o recorte para a IA.")

with st.sidebar:
    st.header("1. Preencher Banco (Overpass)")
    cidade_setup = st.text_input("Cidade", value="Guarulhos")
    uf_setup = st.text_input("UF", value="SP", max_chars=2)
    if st.button("Baixar e salvar no SQLite", use_container_width=True):
        if not cidade_setup.strip() or not uf_setup.strip():
            st.warning("Informe cidade e UF.")
        else:
            with st.spinner(f"Consultando Overpass API para {cidade_setup}/{uf_setup}..."):
                try:
                    dados = baixar_farmacias(cidade_setup, uf_setup)
                    qtd = salvar_no_banco(dados, cidade_setup, uf_setup)
                    st.success(f"{qtd} registros processados e salvos em `{DB_PATH}`.")
                except Exception as e:
                    st.error(str(e))

    st.divider()
    st.header("Configuração da IA")
    modelo_ia = st.selectbox(
        "Modelo Gemini",
        options=["gemini-2.5-flash", "gemini-2.5-flash-lite"],
        index=0,
    )

    conn_info = get_conn()
    total_db = conn_info.execute("SELECT COUNT(*) FROM drogarias").fetchone()[0]
    resumo_cidades = conn_info.execute(
        "SELECT cidade, uf, COUNT(*) AS total FROM drogarias GROUP BY cidade, uf ORDER BY total DESC"
    ).fetchall()
    conn_info.close()

    st.metric("Total no banco local", total_db)
    if resumo_cidades:
        st.dataframe(
            pd.DataFrame(resumo_cidades, columns=["Cidade", "UF", "Qtd"]),
            hide_index=True,
            use_container_width=True,
        )

st.subheader("2. Filtrar Região e Gerar Recorte")
col1, col2, col3 = st.columns(3)
with col1:
    cidade_filtro = st.text_input("Cidade do filtro", value=cidade_setup)
    uf_filtro = st.text_input("UF do filtro", value=uf_setup, max_chars=2)
with col2:
    bairro_filtro = st.text_input("Bairro / trecho do endereço (opcional)", value="")
    limite_filtro = st.slider("Máximo de farmácias no recorte", min_value=1, max_value=20, value=8)
with col3:
    usar_coords = st.checkbox("Filtrar por coordenadas (lat/lng)")
    lat_filtro = st.number_input("Latitude", value=-23.4543, format="%.6f", disabled=not usar_coords)
    lng_filtro = st.number_input("Longitude", value=-46.5337, format="%.6f", disabled=not usar_coords)
    raio_filtro = st.slider("Raio (km)", min_value=0.5, max_value=15.0, value=3.0, step=0.5, disabled=not usar_coords)

pergunta_usuario = st.text_area(
    "Mensagem / pergunta do usuário",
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
    )

    texto_recorte, prompt_final = montar_recorte_e_prompt(pergunta_usuario, resultados)
    st.session_state["ultimo_prompt"] = prompt_final
    st.session_state["ultimo_recorte"] = texto_recorte
    st.session_state["ultimos_resultados"] = resultados

if "ultimo_prompt" in st.session_state:
    st.markdown("### Recorte gerado pelo sistema (enviado à IA)")
    if st.session_state["ultimos_resultados"]:
        df_res = pd.DataFrame(
            st.session_state["ultimos_resultados"],
            columns=["Nome", "Endereço", "Telefone", "Horário", "Distância (km)"],
        )
        st.dataframe(df_res, hide_index=True, use_container_width=True)

    with st.expander("Ver prompt completo montado pelo sistema", expanded=True):
        st.code(st.session_state["ultimo_prompt"], language="text")

    st.subheader("3. Enviar o recorte para a IA")
    if st.button("Enviar para a IA agora"):
        with st.spinner("Consultando a IA com o recorte filtrado..."):
            try:
                resposta_ia = chamar_gemini(st.session_state["ultimo_prompt"], modelo_ia)
                st.markdown("### Resposta da IA")
                st.write(resposta_ia)
            except Exception as e:
                st.error(str(e))
