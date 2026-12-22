import hashlib
import json
import sqlite3
import time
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

HEADERS = {
    "User-Agent": "assistente-drogarias-streamlit/1.2 (contato@exemplo.com.br)",
    "Accept": "application/json, text/plain;q=0.9,*/*;q=0.8",
}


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


def _id_estavel(chave: str) -> int:
    digest = hashlib.sha256(chave.encode("utf-8")).hexdigest()[:12]
    return int(digest, 16) % (2**62)


def _formatar_horario_places(opening_hours: dict | None) -> str:
    if not isinstance(opening_hours, dict):
        return "Não informado"
    linhas = opening_hours.get("weekdayDescriptions") or []
    if isinstance(linhas, list) and linhas:
        return " | ".join(str(x) for x in linhas[:3])
    if opening_hours.get("openNow") is True:
        return "Aberta agora (horário detalhado indisponível)"
    if opening_hours.get("openNow") is False:
        return "Fechada agora"
    return "Não informado"


def buscar_farmacias_google_places(
    cidade: str,
    uf: str,
    bairro: str = "",
    lat: float | None = None,
    lng: float | None = None,
    raio_km: float = 3.0,
    max_resultados: int = 20,
) -> dict:
    api_key = st.secrets.get("GOOGLE_MAPS_API_KEY", "")
    if not api_key:
        raise ValueError(
            "Configure GOOGLE_MAPS_API_KEY em Settings > Secrets no Streamlit Cloud."
        )

    partes_busca = ["farmácia drogaria"]
    if bairro.strip():
        partes_busca.append(bairro.strip())
    partes_busca.extend([cidade.strip(), uf.strip().upper()])
    text_query = " ".join(partes_busca)

    payload: dict = {
        "textQuery": text_query,
        "languageCode": "pt-BR",
        "regionCode": "BR",
        "includedType": "pharmacy",
        "maxResultCount": max(1, min(int(max_resultados), 20)),
    }

    if lat is not None and lng is not None:
        raio_m = float(max(500.0, min(raio_km * 1000.0, 50000.0)))
        payload["locationBias"] = {
            "circle": {
                "center": {"latitude": float(lat), "longitude": float(lng)},
                "radius": raio_m,
            }
        }

    resp = requests.post(
        "https://places.googleapis.com/v1/places:searchText",
        json=payload,
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": (
                "places.id,"
                "places.displayName,"
                "places.formattedAddress,"
                "places.location,"
                "places.nationalPhoneNumber,"
                "places.internationalPhoneNumber,"
                "places.regularOpeningHours,"
                "places.currentOpeningHours"
            ),
        },
        timeout=(8, 30),
    )
    resp.raise_for_status()
    data = resp.json()

    elements = []
    for place in data.get("places", []) or []:
        loc = place.get("location") or {}
        display = place.get("displayName") or {}
        nome = display.get("text") or "Farmácia sem nome"
        endereco = place.get("formattedAddress") or ""
        telefone = (
            place.get("nationalPhoneNumber")
            or place.get("internationalPhoneNumber")
            or "Não informado"
        )
        horario = _formatar_horario_places(
            place.get("currentOpeningHours") or place.get("regularOpeningHours")
        )
        place_id = place.get("id") or f"{nome}|{endereco}"

        elements.append(
            {
                "id": _id_estavel(f"gplaces:{place_id}"),
                "lat": loc.get("latitude"),
                "lon": loc.get("longitude"),
                "tags": {
                    "name": nome,
                    "addr:full": endereco,
                    "phone": telefone,
                    "opening_hours": horario,
                },
            }
        )

    if not elements:
        raise RuntimeError("Google Places não retornou farmácias para essa busca.")
    return {"elements": elements}


def _post_overpass_json(query: str) -> tuple[dict | None, list[str]]:
    erros: list[str] = []
    for url in OVERPASS_ENDPOINTS:
        try:
            resp = requests.post(
                url,
                data={"data": query},
                headers=HEADERS,
                timeout=(8, 35),
            )
            body_preview = (resp.text or "").strip()[:160].replace("\n", " ")
            if resp.status_code != 200:
                erros.append(f"{url} -> HTTP {resp.status_code}: {body_preview}")
                time.sleep(1.5)
                continue

            try:
                payload = resp.json()
            except ValueError as exc:
                erros.append(f"{url} -> JSON inválido ({exc}): {body_preview}")
                time.sleep(1.5)
                continue

            if isinstance(payload, dict) and payload.get("elements"):
                return payload, erros
            erros.append(f"{url} -> 0 elementos retornados")
        except Exception as exc:
            erros.append(f"{url} -> {type(exc).__name__}: {exc}")
        time.sleep(1.5)
    return None, erros


def baixar_farmacias(
    cidade: str,
    uf: str,
    lat: float | None = None,
    lng: float | None = None,
    raio_km: float = 3.0,
) -> tuple[dict, list[str]]:
    cidade_limpa = cidade.strip().replace('"', "")
    uf_limpa = uf.strip().upper().replace('"', "")

    queries = [
        f"""
        [out:json][timeout:35];
        area["name"="{cidade_limpa}"]["boundary"="administrative"]->.a;
        (
          node(area.a)["amenity"="pharmacy"];
          way(area.a)["amenity"="pharmacy"];
        );
        out center;
        """,
        f"""
        [out:json][timeout:35];
        area["name"="{cidade_limpa}"]["admin_level"="8"]->.a;
        (
          node(area.a)["amenity"="pharmacy"];
          way(area.a)["amenity"="pharmacy"];
        );
        out center;
        """,
    ]

    if lat is not None and lng is not None:
        raio_m = int(max(500, min(raio_km * 1000, 15000)))
        queries.append(
            f"""
            [out:json][timeout:35];
            (
              node["amenity"="pharmacy"](around:{raio_m},{lat},{lng});
              way["amenity"="pharmacy"](around:{raio_m},{lat},{lng});
            );
            out center;
            """
        )

    todos_erros: list[str] = []
    for q in queries:
        payload, erros = _post_overpass_json(q)
        todos_erros.extend(erros)
        if payload:
            return payload, todos_erros

    raise RuntimeError(
        f"Overpass indisponível para {cidade_limpa}/{uf_limpa}:\n"
        + "\n".join(todos_erros[-6:])
    )


def buscar_farmacias_nominatim(cidade: str, uf: str, limite: int = 50) -> dict:
    q = f"farmacia {cidade.strip()} {uf.strip().upper()}"
    resp = requests.get(
        "https://nominatim.openstreetmap.org/search",
        params={
            "q": q,
            "format": "jsonv2",
            "addressdetails": 1,
            "limit": limite,
        },
        headers=HEADERS,
        timeout=(8, 25),
    )
    resp.raise_for_status()
    itens = resp.json()
    if not isinstance(itens, list) or not itens:
        raise RuntimeError("Nominatim não retornou farmácias para essa busca.")

    elements = []
    for idx, item in enumerate(itens):
        addr = item.get("address") or {}
        rua = addr.get("road") or ""
        num = addr.get("house_number") or ""
        bairro = addr.get("suburb") or addr.get("neighbourhood") or ""
        partes_end = [p for p in [f"{rua} {num}".strip(), bairro] if p]
        endereco = " - ".join(partes_end) or item.get("display_name", "")
        nome = (
            item.get("name")
            or (item.get("display_name", "").split(",")[0])
            or "Farmácia sem nome"
        )

        elements.append(
            {
                "id": -(100000 + idx),
                "lat": float(item["lat"]),
                "lon": float(item["lon"]),
                "tags": {
                    "name": nome,
                    "addr:full": endereco,
                },
            }
        )
    return {"elements": elements}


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
            bairro = (
                tags.get("addr:suburb", "") or tags.get("addr:neighbourhood", "") or ""
            )
            partes_end = [p for p in [f"{rua} {num}".strip(), bairro] if p]
            endereco = (
                " - ".join(partes_end)
                if partes_end
                else (tags.get("addr:full", "") or "")
            )

            nome = tags.get("name") or "Farmácia sem nome"
            telefone = (
                tags.get("phone") or tags.get("contact:phone") or "Não informado"
            )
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
            lat,
            lat,
            lng,
            lng,
            cidade_param,
            uf_param,
            lat,
            lat,
            lng,
            lng,
            delta_sq,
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

try:
    get_conn()
except Exception as exc:
    st.error(f"Falha ao inicializar SQLite: {exc}")
    st.stop()

st.title("Fluxo de Drogarias: Banco Local → Filtro SQL → IA")
st.caption(
    "Etapas iniciais para popular o SQLite, filtrar por região e enviar apenas o recorte para a IA."
)

with st.sidebar:
    st.header("1. Preencher Banco")
    fonte_dados = st.selectbox(
        "Fonte de coleta",
        options=[
            "Google Places API (telefone + horário)",
            "Overpass + fallback Nominatim",
        ],
        index=0,
    )
    cidade_setup = st.text_input("Cidade", value="Guarulhos")
    uf_setup = st.text_input("UF", value="SP", max_chars=2)
    bairro_setup = st.text_input("Bairro para busca (opcional)", value="")
    max_places = st.slider("Máximo na coleta (Google Places)", 5, 20, 20)

    usar_raio_download = st.checkbox("Usar centro/raio na coleta", value=True)
    lat_dl = st.number_input(
        "Lat base", value=-23.4543, format="%.6f", disabled=not usar_raio_download
    )
    lng_dl = st.number_input(
        "Lng base", value=-46.5337, format="%.6f", disabled=not usar_raio_download
    )
    raio_dl = st.slider(
        "Raio coleta (km)", 1.0, 15.0, 3.0, 0.5, disabled=not usar_raio_download
    )

    if st.button("Baixar e salvar no SQLite", use_container_width=True):
        if not cidade_setup.strip() or not uf_setup.strip():
            st.warning("Informe cidade e UF.")
        else:
            with st.spinner(
                f"Consultando farmácias para {cidade_setup}/{uf_setup}..."
            ):
                if fonte_dados.startswith("Google Places"):
                    try:
                        dados_gp = buscar_farmacias_google_places(
                            cidade=cidade_setup,
                            uf=uf_setup,
                            bairro=bairro_setup,
                            lat=lat_dl if usar_raio_download else None,
                            lng=lng_dl if usar_raio_download else None,
                            raio_km=raio_dl,
                            max_resultados=max_places,
                        )
                        qtd = salvar_no_banco(dados_gp, cidade_setup, uf_setup)
                        st.success(
                            f"{qtd} registros salvos em `{DB_PATH}` (Google Places, com telefone)."
                        )
                    except Exception as e_gp:
                        st.error(f"Google Places falhou: {e_gp}")
                else:
                    try:
                        dados, logs_dl = baixar_farmacias(
                            cidade_setup,
                            uf_setup,
                            lat=lat_dl if usar_raio_download else None,
                            lng=lng_dl if usar_raio_download else None,
                            raio_km=raio_dl,
                        )
                        qtd = salvar_no_banco(dados, cidade_setup, uf_setup)
                        st.success(f"{qtd} registros salvos em `{DB_PATH}` (Overpass).")
                        if logs_dl:
                            with st.expander("Logs de tentativas (Overpass)"):
                                st.code("\n".join(logs_dl[-5:]))
                    except Exception as e:
                        try:
                            dados_nom = buscar_farmacias_nominatim(
                                cidade_setup, uf_setup
                            )
                            qtd = salvar_no_banco(dados_nom, cidade_setup, uf_setup)
                            st.warning(
                                f"Overpass fora do ar; fallback Nominatim salvou {qtd} registros em `{DB_PATH}`."
                            )
                            with st.expander("Ver erro do Overpass"):
                                st.code(str(e))
                        except Exception as e2:
                            st.error(
                                f"{e}\n\nFallback Nominatim também falhou: {e2}"
                            )

    st.divider()
    st.subheader("Importar CSV/JSON (contingência)")
    arquivo_up = st.file_uploader(
        "Enviar drogarias (.csv ou .json)", type=["csv", "json"]
    )
    if arquivo_up is not None and st.button(
        "Importar arquivo", use_container_width=True
    ):
        try:
            if arquivo_up.name.endswith(".csv"):
                df_up = pd.read_csv(arquivo_up)
            else:
                raw = json.load(arquivo_up)
                df_up = pd.DataFrame(
                    raw.get("elements", raw) if isinstance(raw, dict) else raw
                )
            qtd_imp = importar_df_no_banco(df_up)
            st.success(f"{qtd_imp} registros importados para `{DB_PATH}`.")
        except Exception as e:
            st.error(f"Erro ao importar: {e}")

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
    limite_filtro = st.slider(
        "Máximo de farmácias no recorte", min_value=1, max_value=20, value=8
    )
with col3:
    usar_coords = st.checkbox("Filtrar por coordenadas (lat/lng)")
    lat_filtro = st.number_input(
        "Latitude", value=-23.4543, format="%.6f", disabled=not usar_coords
    )
    lng_filtro = st.number_input(
        "Longitude", value=-46.5337, format="%.6f", disabled=not usar_coords
    )
    raio_filtro = st.slider(
        "Raio (km)",
        min_value=0.5,
        max_value=15.0,
        value=3.0,
        step=0.5,
        disabled=not usar_coords,
    )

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
