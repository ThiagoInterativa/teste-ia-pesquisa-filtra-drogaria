import time


def baixar_farmacias(cidade: str, uf: str) -> dict:
    cidade_limpa = cidade.strip().replace('"', "")
    uf_limpa = uf.strip().upper().replace('"', "")

    queries = [
        f"""
        [out:json][timeout:45];
        area["name"="{cidade_limpa}"]["boundary"="administrative"]->.a;
        (
          node(area.a)["amenity"="pharmacy"];
          way(area.a)["amenity"="pharmacy"];
          relation(area.a)["amenity"="pharmacy"];
        );
        out center;
        """,
        f"""
        [out:json][timeout:45];
        area["name"="{cidade_limpa}"]["admin_level"="8"]->.a;
        (
          node(area.a)["amenity"="pharmacy"];
          way(area.a)["amenity"="pharmacy"];
        );
        out center;
        """,
    ]

    headers = {
        "User-Agent": "assistente-drogarias-streamlit/1.0 (contato@seudominio.com.br)",
        "Accept": "application/json",
    }

    erros = []
    for query in queries:
        for url in OVERPASS_ENDPOINTS:
            try:
                resp = requests.post(
                    url,
                    data={"data": query},
                    headers=headers,
                    timeout=(10, 45),  # 10s conectar, 45s responder
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("elements"):
                    return payload
                erros.append(f"{url}: resposta vazia")
            except Exception as exc:
                erros.append(f"{url}: {type(exc).__name__}: {exc}")
            time.sleep(1.5)

    raise RuntimeError("Falha ao consultar Overpass API:\n" + "\n".join(erros[-6:]))
