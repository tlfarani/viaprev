import datetime
import io
import os
import tempfile
import zipfile

import folium
import geopandas as gpd
import networkx as nx
import pandas as pd
import streamlit as st
from shapely.geometry import LineString, Point, box
from shapely.ops import substring
from streamlit_folium import st_folium

# Configuração da página do Streamlit
st.set_page_config(
    layout="wide",
    page_title="ViaPrev: Planejador Nacional de Vistoria Ferroviária",
    page_icon="🚆",
)

st.title("🚆 ViaPrev: Planejador de Vistoria Ferroviária com Matriz de Risco")
st.markdown(
    "Análise multicritério interestadual com identificação de Alvos Críticos de 1 km para vistoria in loco e triagem rápida de acidentes (SIEMA)."
)

# --- 1. INICIALIZAÇÃO DA MEMÓRIA DO APP ---
if "dados_calculados" not in st.session_state:
    st.session_state.dados_calculados = None

if "acidente_calculado" not in st.session_state:
    st.session_state.acidente_calculado = None

if "exibir_readme" not in st.session_state:
    st.session_state.exibir_readme = False


# --- 2. CARREGAMENTO DOS DADOS NACIONAIS BASE (PARQUETS LOCAIS) ---
@st.cache_data(show_spinner=False)
def carregar_bases_nacionais():
    sedes_municipios = gpd.read_parquet("dados/sedes_municipios.parquet")
    estados_br = gpd.read_parquet("dados/estados_br.parquet")
    if sedes_municipios.crs is None:
        sedes_municipios.set_crs(epsg=4326, inplace=True)
    if estados_br.crs is None:
        estados_br.set_crs(epsg=4326, inplace=True)
    try:
        malha_ferroviaria = gpd.read_parquet("dados/malha_ferroviaria.parquet")
        if malha_ferroviaria.crs is None:
            malha_ferroviaria.set_crs(epsg=4326, inplace=True)
    except Exception:
        st.sidebar.error("❌ Arquivo 'dados/malha_ferroviaria.parquet' ausente!")
        malha_ferroviaria = gpd.GeoDataFrame(
            geometry=[LineString([(0, 0), (0, 0)])], crs="EPSG:4326"
        )
    return malha_ferroviaria, sedes_municipios, estados_br


with st.spinner("Carregando bases geográficas de apoio..."):
    malha, sedes, estados = carregar_bases_nacionais()


@st.cache_data(show_spinner=False)
def carregar_documentacao_readme():
    if os.path.exists("README.md"):
        with open("README.md", "r", encoding="utf-8") as f:
            return f.read()
    return "⚠️ Arquivo `README.md` não localizado na raiz do repositório."


if st.button("📖 Exibir / Ocultar Manual do Sistema (README)", type="secondary"):
    st.session_state.exibir_readme = not st.session_state.exibir_readme

if st.session_state.exibir_readme:
    with st.container():
        st.markdown("---")
        st.markdown(carregar_documentacao_readme())
        st.markdown("---")


# --- 3. FUNÇÕES AUXILIARES DE GRAFOS, CAMADAS E API IBAMA ---
def extrair_grafo_ferroviario(gdf_ferrovia):
    G = nx.Graph()
    for _, row in gdf_ferrovia.iterrows():
        geom = row.geometry
        if geom.is_empty:
            continue
        linhas = [geom] if geom.geom_type == "LineString" else geom.geoms
        for linha in list(linhas):
            coords = list(linha.coords)
            if len(coords) < 2:
                continue
            for i in range(len(coords) - 1):
                no_u, no_v = coords[i], coords[i + 1]
                distancia_km = (
                    ((no_u[0] - no_v[0]) ** 2 + (no_u[1] - no_v[1]) ** 2) ** 0.5
                ) / 1000
                G.add_edge(no_u, no_v, weight=distancia_km)
    return G


def encontrar_no_mais_proximo(grafo, ponto_cidade):
    nos = list(grafo.nodes)
    if not nos:
        return (0, 0)
    cx, cy = ponto_cidade.x, ponto_cidade.y
    return min(nos, key=lambda no: (no[0] - cx) ** 2 + (no[1] - cy) ** 2)


def carregar_camada_com_telemetria(caminho_parquet, bbox_wgs84, nome_camada):
    log = {"camada": nome_camada, "status": "Não executado", "registros": 0}
    if not os.path.exists(caminho_parquet):
        log["status"] = "⚠️ Arquivo opcional ausente"
        return gpd.GeoDataFrame(geometry=[], crs="EPSG:4326"), log
    try:
        gdf = gpd.read_parquet(caminho_parquet, bbox=bbox_wgs84)
        gdf = (
            gdf.to_crs(epsg=4326)
            if gdf.crs is not None
            else gdf.set_crs(epsg=4326)
        )
        log["status"] = "🟢 Sucesso (BBox Nativo)"
        log["registros"] = len(gdf)
        if len(gdf) == 0:
            gdf_completo = gpd.read_parquet(caminho_parquet)
            gdf_completo = (
                gdf_completo.to_crs(epsg=4326)
                if gdf_completo.crs is not None
                else gdf_completo.set_crs(epsg=4326)
            )
            area_busca = box(*bbox_wgs84)
            gdf = gdf_completo[gdf_completo.intersects(area_busca)].copy()
            log["registros"] = len(gdf)
            log["status"] = "🟢 Sucesso (Mapeamento RAM)"
        return gdf, log
    except Exception:
        try:
            gdf_completo = gpd.read_parquet(caminho_parquet)
            gdf_completo = (
                gdf_completo.to_crs(epsg=4326)
                if gdf_completo.crs is not None
                else gdf_completo.set_crs(epsg=4326)
            )
            area_busca = box(*bbox_wgs84)
            gdf = gdf_completo[gdf_completo.intersects(area_busca)].copy()
            log["registros"] = len(gdf)
            log["status"] = "🟢 Sucesso (Mapeamento RAM)"
            return gdf, log
        except Exception:
            log["status"] = "🔴 Falha Crítica"
            return gpd.GeoDataFrame(geometry=[], crs="EPSG:4326"), log


@st.cache_data(ttl=86400, show_spinner=False)
def carregar_acidentes_ibama_online(bbox_wgs84):
    ano_limite = datetime.datetime.now().year - 5
    base_url = (
        "https://pamgia.ibama.gov.br/server/rest/services/Hosted/"
        "adm_comunicacidente_brasil/FeatureServer/0/query"
    )
    where_clause = f"data_comunicacao >= '{ano_limite}-01-01 00:00:00'"
    query_params = (
        f"?where={where_clause}&outFields=*&outSR=4326&f=geojson"
    )
    try:
        gdf_acidentes = gpd.read_file(base_url + query_params)
        if gdf_acidentes.crs is None:
            gdf_acidentes.set_crs(epsg=4326, inplace=True)
        area_busca = box(*bbox_wgs84)
        gdf_filtrado = gdf_acidentes[gdf_acidentes.intersects(area_busca)].copy()
        return gdf_filtrado, {
            "camada": "Acidentes Ambientais (IBAMA)",
            "status": "🟢 Sucesso (API Online)",
            "registros": len(gdf_filtrado),
        }
    except Exception as e:
        return gpd.GeoDataFrame(geometry=[], crs="EPSG:4326"), {
            "camada": "Acidentes Ambientais (IBAMA)",
            "status": f"⚠️ Indisponível: {e}",
            "registros": 0,
        }


def otimizar_camada_para_mapa(gdf, corredor, tipo_esperado="polygon"):
    if gdf is None or gdf.empty:
        return None
    try:
        sub_gdf = gpd.clip(gdf, corredor)
    except Exception:
        sub_gdf = gdf[gdf.intersects(corredor)].copy()
        sub_gdf["geometry"] = sub_gdf.geometry.intersection(corredor)

    if sub_gdf.empty:
        return None

    sub_gdf["geometry"] = sub_gdf.geometry.make_valid()
    sub_gdf = sub_gdf[~sub_gdf.geometry.is_empty]
    sub_gdf = sub_gdf.explode(index_parts=True)

    if tipo_esperado == "polygon":
        sub_gdf = sub_gdf[
            sub_gdf.geometry.type.isin(["Polygon", "MultiPolygon"])
        ]
    elif tipo_esperado == "line":
        sub_gdf = sub_gdf[
            sub_gdf.geometry.type.isin(["LineString", "MultiLineString"])
        ]

    if sub_gdf.empty:
        return None

    sub_gdf["geometry"] = sub_gdf.geometry.simplify(
        0.0003, preserve_topology=True
    )
    return sub_gdf if not sub_gdf.empty else None


def adicionar_camadas_base_folium(mapa):
    folium.TileLayer(
        tiles="https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        attr="Esri",
        name="🛰️ Satélite (Esri)",
        overlay=False,
        control=True,
    ).add_to(mapa)


# --- 4. INTERFACE DO USUÁRIO ---
modo_app = st.sidebar.radio(
    "Modo de Operação:",
    ["🗓️ Planejamento de Vistoria (Rota)", "🚨 Atendimento a Acidentes (SIEMA)"],
    index=0,
)
st.sidebar.markdown("---")

if modo_app == "🗓️ Planejamento de Vistoria (Rota)":
    st.sidebar.header("1. Roteiro de Fiscalização")
    lista_ufs = sorted(sedes["abbrev_state"].unique())

    # 4.1. Configuração da Partida
    st.sidebar.subheader("🛫 Ponto de Partida")
    uf_origem = st.sidebar.selectbox(
        "UF de Partida:",
        lista_ufs,
        index=lista_ufs.index("SP") if "SP" in lista_ufs else 0,
    )
    sedes_origem_df = sedes[sedes["abbrev_state"] == uf_origem].sort_values(
        by="name_muni"
    )
    muni_origem = st.sidebar.selectbox(
        "Município de Partida:",
        sedes_origem_df["name_muni"].unique(),
        index=0,
    )

    # 4.2. Injeção Dinâmica de Paradas Intermediárias
    st.sidebar.subheader("📍 Paradas Intermediárias")
    num_paradas = st.sidebar.number_input(
        "Quantidade de paradas adicionais:",
        min_value=0,
        max_value=6,
        value=0,
        step=1,
    )
    listagem_paradas_gui = []

    for idx_p in range(int(num_paradas)):
        st.sidebar.markdown(f"*📌 Configuração da Parada {idx_p + 1}*")
        uf_p = st.sidebar.selectbox(
            f"UF da Parada {idx_p + 1}:",
            lista_ufs,
            index=lista_ufs.index("SP") if "SP" in lista_ufs else 0,
            key=f"uf_parada_{idx_p}",
        )
        sedes_p_df = sedes[sedes["abbrev_state"] == uf_p].sort_values(
            by="name_muni"
        )
        muni_p = st.sidebar.selectbox(
            f"Município da Parada {idx_p + 1}:",
            sedes_p_df["name_muni"].unique(),
            index=0,
            key=f"muni_parada_{idx_p}",
        )
        listagem_paradas_gui.append(
            {"uf": uf_p, "muni": muni_p, "df_filtrado": sedes_p_df}
        )

    # 4.3. Configuração do Destino
    st.sidebar.subheader("🛬 Ponto de Destino")
    uf_destino = st.sidebar.selectbox(
        "UF de Destino:",
        lista_ufs,
        index=lista_ufs.index("SP") if "SP" in lista_ufs else 0,
    )
    sedes_destino_df = sedes[sedes["abbrev_state"] == uf_destino].sort_values(
        by="name_muni"
    )
    muni_destino = st.sidebar.selectbox(
        "Município de Destino:",
        sedes_destino_df["name_muni"].unique(),
        index=min(1, len(sedes_destino_df) - 1),
    )

    st.sidebar.header("2.1. Controle de Concessionárias")
    if "concessionaria" in malha.columns:
        col_concess_alvo = "concessionaria"
        lista_concessionarias = sorted(malha[col_concess_alvo].unique())
        default_selecao = [
            c
            for c in lista_concessionarias
            if "PAULISTA" in c or "MRS" in c or "CENTRO" in c
        ]
    else:
        col_concess_alvo = None
        lista_concessionarias = []
        default_selecao = []

    if col_concess_alvo:
        concessionarias_selecionadas = st.sidebar.multiselect(
            "Ferrovias autorizadas para o traçado:",
            options=lista_concessionarias,
            default=default_selecao,
        )
    else:
        concessionarias_selecionadas = None

    st.sidebar.header("3. Cronograma")
    num_trechos = st.sidebar.number_input(
        "Quantidade de trechos a dividir:", min_value=1, value=3
    )

    usar_acidentes_api = st.sidebar.checkbox(
        "Consultar Acidentes IBAMA Online (últimos 5 anos)",
        value=False,
        help="Requisita a API REST do PAMGIA/IBAMA (pode levar alguns segundos).",
    )
else:
    st.sidebar.header("1. Coordenada do Acidente (SIEMA)")
    coord_acidente_txt = st.sidebar.text_input(
        "Cole a coordenada (lat, lon):",
        placeholder="-23.97577, -46.63267",
        help="Use graus decimais com ponto, separados por vírgula.",
    )
    raio_analise_m = st.sidebar.slider(
        "Raio de análise (metros):",
        min_value=200,
        max_value=5000,
        value=1000,
        step=100,
    )
    usar_acidentes_api = False

# Pesos compartilhados pelos dois modos
st.sidebar.header("⚙️ 4. Pesos de Criticidade (1 a 5)")
w_ti = st.sidebar.slider("🏹 Terras Indígenas", 1, 5, value=5)
w_risco = st.sidebar.slider("⚠️ Riscos Geológicos", 1, 5, value=4)
w_uc = st.sidebar.slider("🌳 Unidades de Conservação", 1, 5, value=4)
w_setores = st.sidebar.slider("👥 Adensamento / Censo", 1, 5, value=2)
w_rios = st.sidebar.slider("💧 Hidrografia / Rios", 1, 5, value=2)
w_acidentes = (
    st.sidebar.slider("💥 Acidentes Ambientais (IBAMA)", 1, 5, value=4)
    if usar_acidentes_api
    else 0
)

st.sidebar.markdown("---")
st.sidebar.caption(
    "🛰️ **Desenvolvedor do Sistema:**\n\n"
    "**Tiago Luz Farani**\n\n"
    "*Analista Ambiental — IBAMA*"
)

# =============================================================================
# MODO 1: PLANEJAMENTO DE VISTORIA (ROTA)
# =============================================================================
if modo_app == "🗓️ Planejamento de Vistoria (Rota)":
    # --- 5. MOTOR DE CÁLCULO MULTI-PARADAS E ANÁLISE MULTICRITÉRIO ---
    if st.sidebar.button(
        "Calcular Rota e Priorizar Trechos", use_container_width=True
    ):
        if len(malha) == 1 and malha.geometry.iloc[0].coords[0] == (0, 0):
            st.error("A base ferroviária está ausente.")
        else:
            passo_atual = "Inicialização do botão de cálculo"

            with st.spinner("Processando análises geoespaciais em rede..."):
                try:
                    passo_atual = (
                        "Filtragem da malha ferroviária por operadora"
                    )
                    malha_filtrada = malha.copy()
                    if concessionarias_selecionadas and col_concess_alvo:
                        malha_filtrada = malha_filtrada[
                            malha_filtrada[col_concess_alvo].isin(
                                concessionarias_selecionadas
                            )
                        ]

                    passo_atual = (
                        "Construção do Grafo Topológico (Nós e Arestas)"
                    )
                    G = extrair_grafo_ferroviario(
                        malha_filtrada.to_crs(epsg=5880)
                    )

                    passo_atual = (
                        "Estruturando fila ordenada de paradas do roteiro"
                    )
                    pontos_geometria = []
                    nomes_municipios = []
                    coords_wgs84_cidades = []

                    p_orig = sedes_origem_df[
                        sedes_origem_df["name_muni"] == muni_origem
                    ].geometry.values[0]
                    p_orig_wgs = (
                        sedes_origem_df[
                            sedes_origem_df["name_muni"] == muni_origem
                        ]
                        .to_crs(epsg=4326)
                        .geometry.values[0]
                    )
                    pontos_geometria.append(p_orig)
                    nomes_municipios.append(muni_origem)
                    coords_wgs84_cidades.append((p_orig_wgs.y, p_orig_wgs.x))

                    for p_gui in listagem_paradas_gui:
                        p_geom = p_gui["df_filtrado"][
                            p_gui["df_filtrado"]["name_muni"] == p_gui["muni"]
                        ].geometry.values[0]
                        p_wgs = (
                            p_gui["df_filtrado"][
                                p_gui["df_filtrado"]["name_muni"]
                                == p_gui["muni"]
                            ]
                            .to_crs(epsg=4326)
                            .geometry.values[0]
                        )
                        pontos_geometria.append(p_geom)
                        nomes_municipios.append(p_gui["muni"])
                        coords_wgs84_cidades.append((p_wgs.y, p_wgs.x))

                    p_dest = sedes_destino_df[
                        sedes_destino_df["name_muni"] == muni_destino
                    ].geometry.values[0]
                    p_dest_wgs = (
                        sedes_destino_df[
                            sedes_destino_df["name_muni"] == muni_destino
                        ]
                        .to_crs(epsg=4326)
                        .geometry.values[0]
                    )
                    pontos_geometria.append(p_dest)
                    nomes_municipios.append(muni_destino)
                    coords_wgs84_cidades.append((p_dest_wgs.y, p_dest_wgs.x))

                    passo_atual = (
                        "Atração espacial das coordenadas urbanas para nós do grafo"
                    )
                    gdf_pontos_m = gpd.GeoDataFrame(
                        geometry=pontos_geometria, crs="EPSG:4326"
                    ).to_crs(epsg=5880)
                    nos_cadeia_ferroviaria = [
                        encontrar_no_mais_proximo(G, geom)
                        for geom in gdf_pontos_m.geometry
                    ]

                    passo_atual = "Encadeamento consecutivo de Menor Caminho"
                    caminho_completo_nos = []

                    for step in range(len(nos_cadeia_ferroviaria) - 1):
                        no_start = nos_cadeia_ferroviaria[step]
                        no_end = nos_cadeia_ferroviaria[step + 1]
                        if no_start == no_end:
                            continue
                        try:
                            trecho_nos = nx.shortest_path(
                                G, source=no_start, target=no_end, weight="weight"
                            )
                            if not caminho_completo_nos:
                                caminho_completo_nos.extend(trecho_nos)
                            else:
                                caminho_completo_nos.extend(trecho_nos[1:])
                        except nx.NetworkXNoPath:
                            raise nx.NetworkXNoPath(
                                f"Sem conexão ferroviária contínua instalada entre '{nomes_municipios[step]}' e '{nomes_municipios[step + 1]}'."
                            )

                    if not caminho_completo_nos:
                        st.error(
                            "Erro topológico: Todos os pontos informados foram atraídos para um único nó no grafo."
                        )
                        st.stop()

                    rota_unificada = LineString(caminho_completo_nos)
                    comprimento_total_km = sum(
                        G[caminho_completo_nos[i]][caminho_completo_nos[i + 1]][
                            "weight"
                        ]
                        for i in range(len(caminho_completo_nos) - 1)
                    )

                    passo_atual = "Cálculo da BBox expandida em WGS84"
                    gdf_rota_temp = gpd.GeoDataFrame(
                        geometry=[rota_unificada], crs="EPSG:5880"
                    ).to_crs(epsg=4326)
                    bbox_rota = gdf_rota_temp.geometry.iloc[0].bounds
                    margin = 0.15
                    bbox_expandida = (
                        bbox_rota[0] - margin,
                        bbox_rota[1] - margin,
                        bbox_rota[2] + margin,
                        bbox_rota[3] + margin,
                    )

                    # Carregamento particionado de rios por UF
                    passo_atual = "Identificando estados interceptados pela rota"
                    estados_interceptados = estados[
                        estados.intersects(gdf_rota_temp.geometry.iloc[0])
                    ]
                    lista_ufs_rota = (
                        estados_interceptados["abbrev_state"]
                        .str.lower()
                        .unique()
                        .tolist()
                    )

                    listagem_gdfs_rios = []
                    registros_rios_totais = 0
                    status_rio_log = "🟢 Sucesso (Particionado)"

                    for uf_rio in lista_ufs_rota:
                        caminho_rio_uf = f"dados/rios/rios_{uf_rio}.parquet"
                        if os.path.exists(caminho_rio_uf):
                            try:
                                gdf_rio_uf = gpd.read_parquet(caminho_rio_uf)
                                area_busca = box(*bbox_expandida)
                                gdf_rio_uf = gdf_rio_uf[
                                    gdf_rio_uf.intersects(area_busca)
                                ].copy()
                                if not gdf_rio_uf.empty:
                                    listagem_gdfs_rios.append(gdf_rio_uf)
                                    registros_rios_totais += len(gdf_rio_uf)
                            except Exception:
                                pass

                    if listagem_gdfs_rios:
                        rios = pd.concat(listagem_gdfs_rios, ignore_index=True)
                        rios = gpd.GeoDataFrame(
                            rios, geometry="geometry", crs="EPSG:4326"
                        )
                    else:
                        rios = gpd.GeoDataFrame(geometry=[], crs="EPSG:4326")
                        status_rio_log = "⚠️ Sem rios mapeados na BBox"

                    ucs, log_uc = carregar_camada_com_telemetria(
                        "dados/unidades_conservacao.parquet",
                        bbox_expandida,
                        "Unidades de Conservação",
                    )
                    tis, log_ti = carregar_camada_com_telemetria(
                        "dados/terras_indigenas.parquet",
                        bbox_expandida,
                        "Terras Indígenas",
                    )
                    riscos, log_risco = carregar_camada_com_telemetria(
                        "dados/areas_risco.parquet",
                        bbox_expandida,
                        "Áreas de Risco (CPRM)",
                    )
                    setores, log_setor = carregar_camada_com_telemetria(
                        "dados/setores_sp.parquet",
                        bbox_expandida,
                        "Setores Censitários (IBGE)",
                    )
                    rodovias, log_rod = carregar_camada_com_telemetria(
                        "dados/rodovias.parquet",
                        bbox_expandida,
                        "Malha Rodoviária",
                    )
                    patios, log_pat = carregar_camada_com_telemetria(
                        "dados/patios_oficinas.parquet",
                        bbox_expandida,
                        "Pátios e Oficinas",
                    )

                    if usar_acidentes_api:
                        acidentes, log_acid = carregar_acidentes_ibama_online(
                            bbox_expandida
                        )
                    else:
                        acidentes = gpd.GeoDataFrame(
                            geometry=[], crs="EPSG:4326"
                        )
                        log_acid = {
                            "camada": "Acidentes Ambientais (IBAMA)",
                            "status": "Desativado",
                            "registros": 0,
                        }

                    log_rio = {
                        "camada": "Hidrografia (Rios)",
                        "status": status_rio_log,
                        "registros": registros_rios_totais,
                    }
                    painel_logs = [
                        log_acid,
                        log_uc,
                        log_ti,
                        log_risco,
                        log_rio,
                        log_setor,
                        log_rod,
                        log_pat,
                    ]

                    soma_pesos = (
                        w_ti
                        + w_risco
                        + w_uc
                        + w_setores
                        + w_rios
                        + w_acidentes
                    )

                    passo_atual = "Clipagem do Corredor Tático (1.5 km)"
                    gdf_corr_m = gpd.GeoDataFrame(
                        geometry=[rota_unificada], crs="EPSG:5880"
                    )
                    corredor_seguro_wgs84 = (
                        gdf_corr_m.buffer(1500).to_crs(epsg=4326).unary_union
                    )

                    passo_atual = "Fatiamento linear em trechos diários"
                    tam_trecho_metros = rota_unificada.length / num_trechos

                    listagem_trechos_diarios = []
                    todos_os_top_micros = []

                    for i in range(num_trechos):
                        passo_atual = (
                            f"Processando Macro Trecho - Dia {i + 1}"
                        )
                        inicio_m = i * tam_trecho_metros
                        fim_m = (i + 1) * tam_trecho_metros
                        sub_trecho_geom = substring(
                            rota_unificada, inicio_m, fim_m
                        )

                        gdf_seg_m = gpd.GeoDataFrame(
                            geometry=[sub_trecho_geom], crs="EPSG:5880"
                        )
                        sub_trecho_wgs = gdf_seg_m.to_crs(
                            epsg=4326
                        ).geometry.iloc[0]
                        buffer_wgs = (
                            gdf_seg_m.buffer(200).to_crs(epsg=4326).iloc[0]
                        )

                        hit_ucs = (
                            ucs[ucs.intersects(buffer_wgs)]["nome_uc"]
                            .unique()
                            .tolist()
                            if not ucs.empty
                            else []
                        )
                        hit_tis = (
                            tis[tis.intersects(buffer_wgs)]["nome_ti"]
                            .unique()
                            .tolist()
                            if not tis.empty
                            else []
                        )
                        hit_riscos = (
                            riscos[riscos.intersects(buffer_wgs)][
                                "classe_risco"
                            ]
                            .unique()
                            .tolist()
                            if not riscos.empty
                            else []
                        )
                        hit_rios = (
                            rios[rios.intersects(buffer_wgs)]["nome_rio"]
                            .unique()
                            .tolist()
                            if not rios.empty
                            else []
                        )
                        count_setores = (
                            len(setores[setores.intersects(buffer_wgs)])
                            if not setores.empty
                            else 0
                        )
                        count_acidentes = (
                            len(acidentes[acidentes.intersects(buffer_wgs)])
                            if not acidentes.empty
                            else 0
                        )

                        hit_patios = (
                            patios[patios.intersects(buffer_wgs)]
                            if not patios.empty
                            else gpd.GeoDataFrame()
                        )
                        nomes_patios = (
                            hit_patios["nome"].unique().tolist()
                            if "nome" in hit_patios.columns
                            else []
                        )

                        list_pn_coords, list_pontes_coords = [], []
                        if not rodovias.empty:
                            rod_hits = rodovias[
                                rodovias.intersects(sub_trecho_wgs)
                            ]
                            if not rod_hits.empty:
                                for g in rod_hits.intersection(sub_trecho_wgs):
                                    if g.geom_type == "Point":
                                        list_pn_coords.append((g.y, g.x))
                                    elif g.geom_type == "MultiPoint":
                                        list_pn_coords.extend(
                                            [(p.y, p.x) for p in g.geoms]
                                        )
                        if not rios.empty:
                            rio_hits = rios[rios.intersects(sub_trecho_wgs)]
                            if not rio_hits.empty:
                                for g in rio_hits.intersection(sub_trecho_wgs):
                                    if g.geom_type == "Point":
                                        list_pontes_coords.append((g.y, g.x))
                                    elif g.geom_type == "MultiPoint":
                                        list_pontes_coords.extend(
                                            [(p.y, p.x) for p in g.geoms]
                                        )

                        nota_ti = 10.0 if len(hit_tis) > 0 else 0.0
                        nota_uc = 8.0 if len(hit_ucs) > 0 else 0.0
                        nota_rio = 5.0 if len(hit_rios) > 0 else 0.0
                        nota_risco = (
                            10.0
                            if any("MUITO ALTO" in r for r in hit_riscos)
                            else (
                                6.0
                                if any("ALTO" in r for r in hit_riscos)
                                else 0.0
                            )
                        )
                        nota_setor = (
                            8.0
                            if count_setores > 25
                            else (4.0 if count_setores > 8 else 0.0)
                        )
                        nota_acidente = (
                            10.0
                            if count_acidentes >= 3
                            else (6.0 if count_acidentes >= 1 else 0.0)
                        )

                        score_macro = (
                            (nota_ti * w_ti)
                            + (nota_risco * w_risco)
                            + (nota_uc * w_uc)
                            + (nota_setor * w_setores)
                            + (nota_rio * w_rios)
                            + (nota_acidente * w_acidentes)
                        ) / soma_pesos
                        criticidade, cor = (
                            ("CRÍTICA", "red")
                            if score_macro >= 4.5
                            else (
                                ("ALTA", "orange")
                                if score_macro >= 2.5
                                else (
                                    ("MÉDIA", "yellow")
                                    if score_macro >= 0.8
                                    else ("BAIXA", "blue")
                                )
                            )
                        )

                        micro_start = inicio_m
                        micro_chunks_dia = []

                        while micro_start < fim_m:
                            micro_end = min(micro_start + 1000.0, fim_m)
                            if (micro_end - micro_start) < 50.0:
                                break

                            micro_geom = substring(
                                rota_unificada, micro_start, micro_end
                            )
                            gdf_micro_m = gpd.GeoDataFrame(
                                geometry=[micro_geom], crs="EPSG:5880"
                            )
                            m_buffer_wgs = (
                                gdf_micro_m.buffer(200)
                                .to_crs(epsg=4326)
                                .iloc[0]
                            )

                            c_lista = list(micro_geom.coords)
                            gdf_pts_micro = gpd.GeoDataFrame(
                                geometry=[Point(c_lista[0]), Point(c_lista[-1])],
                                crs="EPSG:5880",
                            ).to_crs(epsg=4326)
                            coords_str = (
                                f"Lat/Lon Inicial: [{gdf_pts_micro.geometry.iloc[0].y:.5f}, {gdf_pts_micro.geometry.iloc[0].x:.5f}] "
                                f"➡️ Final: [{gdf_pts_micro.geometry.iloc[1].y:.5f}, {gdf_pts_micro.geometry.iloc[1].x:.5f}]"
                            )

                            m_ucs = (
                                ucs[ucs.intersects(m_buffer_wgs)]["nome_uc"]
                                .unique()
                                .tolist()
                                if not ucs.empty
                                else []
                            )
                            m_tis = (
                                tis[tis.intersects(m_buffer_wgs)]["nome_ti"]
                                .unique()
                                .tolist()
                                if not tis.empty
                                else []
                            )
                            m_riscos = (
                                riscos[riscos.intersects(m_buffer_wgs)][
                                    "classe_risco"
                                ]
                                .unique()
                                .tolist()
                                if not riscos.empty
                                else []
                            )
                            m_rios = (
                                rios[rios.intersects(m_buffer_wgs)]["nome_rio"]
                                .unique()
                                .tolist()
                                if not rios.empty
                                else []
                            )
                            m_setores = (
                                len(setores[setores.intersects(m_buffer_wgs)])
                                if not setores.empty
                                else 0
                            )
                            m_acidentes = (
                                len(
                                    acidentes[
                                        acidentes.intersects(m_buffer_wgs)
                                    ]
                                )
                                if not acidentes.empty
                                else 0
                            )

                            m_n_ti = 10.0 if len(m_tis) > 0 else 0.0
                            m_n_uc = 8.0 if len(m_ucs) > 0 else 0.0
                            m_n_rio = 5.0 if len(m_rios) > 0 else 0.0
                            m_n_risco = (
                                10.0
                                if any("MUITO ALTO" in r for r in m_riscos)
                                else (
                                    6.0
                                    if any("ALTO" in r for r in m_riscos)
                                    else 0.0
                                )
                            )
                            m_n_setor = (
                                8.0
                                if m_setores > 6
                                else (4.0 if m_setores > 2 else 0.0)
                            )
                            m_n_acidente = (
                                10.0
                                if m_acidentes >= 2
                                else (6.0 if m_acidentes == 1 else 0.0)
                            )

                            score_micro = (
                                (m_n_ti * w_ti)
                                + (m_n_risco * w_risco)
                                + (m_n_uc * w_uc)
                                + (m_n_setor * w_setores)
                                + (m_n_rio * w_rios)
                                + (m_n_acidente * w_acidentes)
                            ) / soma_pesos

                            if m_acidentes > 0:
                                resumo = f"💥 Acidentes IBAMA: {m_acidentes} registro(s) recente(s)"
                            elif m_ucs and m_riscos:
                                resumo = f"🌳 UC: {m_ucs[0][:15]}... | ⚠️ Risco: {m_riscos[0]}"
                            elif m_ucs:
                                resumo = f"🌳 UC: {m_ucs[0][:25]}..."
                            elif m_riscos:
                                resumo = f"⚠️ Risco CPRM: {m_riscos[0]}"
                            elif m_tis:
                                resumo = f"🏹 TI: {m_tis[0][:25]}..."
                            else:
                                resumo = "Baixa interferência socioambiental direta nos trilhos"

                            micro_chunks_dia.append(
                                {
                                    "id_dia": f"Dia {i + 1}",
                                    "km_inicial": micro_start / 1000,
                                    "km_final": micro_end / 1000,
                                    "score_num": score_micro,
                                    "resumo_interf": resumo,
                                    "coords_str": coords_str,
                                    "geometry": micro_geom,
                                }
                            )
                            micro_start += 1000.0

                        top_5_do_dia = sorted(
                            micro_chunks_dia,
                            key=lambda x: x["score_num"],
                            reverse=True,
                        )[:5]
                        todos_os_top_micros.extend(top_5_do_dia)

                        listagem_trechos_diarios.append(
                            {
                                "id_dia": f"Dia {i + 1}",
                                "km_inicial": inicio_m / 1000,
                                "km_final": fim_m / 1000,
                                "extensao": sub_trecho_geom.length / 1000,
                                "criticidade": criticidade,
                                "score_num": score_macro,
                                "cor_rgb": cor,
                                "interf_uc": (
                                    ", ".join(hit_ucs)
                                    if hit_ucs
                                    else "Nenhuma"
                                ),
                                "interf_ti": (
                                    ", ".join(hit_tis)
                                    if hit_tis
                                    else "Nenhuma"
                                ),
                                "interf_risco": (
                                    ", ".join(hit_riscos)
                                    if hit_riscos
                                    else "Nenhum mapeado"
                                ),
                                "interf_rios": (
                                    ", ".join(hit_rios)
                                    if hit_rios
                                    else "Nenhum grande rio"
                                ),
                                "interf_setores": f"{count_setores} setores urbanos cruzados",
                                "interf_patios": (
                                    ", ".join(nomes_patios)
                                    if nomes_patios
                                    else "Nenhum pátio na faixa de domínio"
                                ),
                                "pn_pontos": list_pn_coords,
                                "pontes_pontes": list_pontes_coords,
                                "geometry": sub_trecho_geom,
                            }
                        )

                    gdf_cronograma = gpd.GeoDataFrame(
                        listagem_trechos_diarios, crs="EPSG:5880"
                    )
                    gdf_top_micros = gpd.GeoDataFrame(
                        todos_os_top_micros,
                        geometry="geometry",
                        crs="EPSG:5880",
                    )

                    if not patios.empty:
                        patios_map = patios[
                            patios.intersects(corredor_seguro_wgs84)
                        ].copy()
                        if not patios_map.empty:
                            patios_map["geometry"] = patios_map.geometry.centroid
                            patios_map["lat"] = patios_map.geometry.y.round(5)
                            patios_map["lon"] = patios_map.geometry.x.round(5)
                            patios_map["nome_exibicao"] = (
                                patios_map["nome"].astype(str).str.strip().str.upper()
                            )
                            patios_map["tipo_logistico"] = (
                                patios_map["tipo_logistico"].astype(str).str.strip()
                            )
                    else:
                        patios_map = gpd.GeoDataFrame(
                            geometry=[], crs="EPSG:4326"
                        )

                    rios_map = otimizar_camada_para_mapa(
                        rios, corredor_seguro_wgs84, tipo_esperado="line"
                    )
                    ucs_map = otimizar_camada_para_mapa(
                        ucs, corredor_seguro_wgs84, tipo_esperado="polygon"
                    )
                    tis_map = otimizar_camada_para_mapa(
                        tis, corredor_seguro_wgs84, tipo_esperado="polygon"
                    )
                    riscos_map = otimizar_camada_para_mapa(
                        riscos, corredor_seguro_wgs84, tipo_esperado="polygon"
                    )
                    rodovias_map = otimizar_camada_para_mapa(
                        rodovias, corredor_seguro_wgs84, tipo_esperado="line"
                    )
                    acidentes_map = (
                        acidentes[
                            acidentes.intersects(corredor_seguro_wgs84)
                        ].copy()
                        if not acidentes.empty
                        else None
                    )

                    st.session_state.dados_calculados = {
                        "nomes_sequencia": nomes_municipios,
                        "coords_cidades": coords_wgs84_cidades,
                        "bbox_rota": bbox_rota,
                        "rota_unificada_m": rota_unificada,
                        "comprimento_total_km": comprimento_total_km,
                        "num_trechos": num_trechos,
                        "gdf_cronograma_wgs84": gdf_cronograma.to_crs(
                            epsg=4326
                        ),
                        "gdf_top_micros_wgs84": gdf_top_micros.to_crs(
                            epsg=4326
                        ),
                        "rios_wgs84": rios_map,
                        "ucs_wgs84": ucs_map,
                        "tis_wgs84": tis_map,
                        "riscos_wgs84": riscos_map,
                        "rodovias_wgs84": rodovias_map,
                        "patios_wgs84": (
                            patios_map if not patios_map.empty else None
                        ),
                        "acidentes_wgs84": acidentes_map,
                        "logs_diagnostico": painel_logs,
                    }
                except nx.NetworkXNoPath as erro_path:
                    st.error(f"❌ **Desconexão na Rede:** {erro_path}")
                except Exception as erro_interno:
                    st.error(
                        "❌ **O aplicativo falhou na execução de um passo geográfico!**"
                    )
                    st.error(f"📍 **Etapa da Falha:** `{passo_atual}`")
                    st.error(f"⚠️ **Detalhes Técnicos:** `{erro_interno}`")

    # --- 6. EXIBIÇÃO EM PAINEL INTELIGENTE ---
    if st.session_state.dados_calculados is not None:
        dados = st.session_state.dados_calculados
        if "erro" in dados:
            st.error(dados["erro"])
        else:
            texto_roteiro = " ➡️ ".join(dados["nomes_sequencia"])
            st.subheader(f"📍 Roteiro Estabelecido: {texto_roteiro}")
            st.success(
                "Análise multicritério por encadeamento de grafos concluída com sucesso!"
            )

            col1, col2 = st.columns(2)
            col1.metric(
                "Distância Total da Malha de Vistoria",
                f"{dados['comprimento_total_km']:.2f} km",
            )
            col2.metric(
                "Meta de Deslocamento Diário",
                f"{(dados['comprimento_total_km'] / dados['num_trechos']):.2f} km/dia",
            )

            st.write("---")
            col_lista, col_mapa = st.columns([4, 5])

            with col_lista:
                st.write("### 🗓️ Matriz de Sensibilidade e Alvos de Fiscalização")
                gdf_wgs84 = dados["gdf_cronograma_wgs84"]
                gdf_micros_wgs84 = dados.get("gdf_top_micros_wgs84", None)

                for _, row in gdf_wgs84.iterrows():
                    texto_trecho = (
                        f"**{row['id_dia']}:** km {row['km_inicial']:.1f} ao "
                        f"{row['km_final']:.1f} ({row['extensao']:.1f} km) — "
                        f"**Score: {row['score_num']:.2f}**"
                    )
                    if row["criticidade"] == "CRÍTICA":
                        st.error(f"🔴 {texto_trecho}")
                    elif row["criticidade"] == "ALTA":
                        st.warning(f"🟠 {texto_trecho}")
                    elif row["criticidade"] == "MÉDIA":
                        st.info(f"🟡 {texto_trecho}")
                    else:
                        st.success(f"🔵 {texto_trecho}")

                    with st.expander(
                        "Ver Cruzamentos e Hotspots de 1 km (Alvos In Loco)"
                    ):
                        if (
                            gdf_micros_wgs84 is not None
                            and not gdf_micros_wgs84.empty
                        ):
                            st.markdown(
                                "🎯 **Top 5 Trechos de 1 km mais Sensíveis para Vistoria Prática:**"
                            )
                            micros_do_dia = gdf_micros_wgs84[
                                gdf_micros_wgs84["id_dia"] == row["id_dia"]
                            ]

                            for _, m_row in micros_do_dia.iterrows():
                                chk_key = f"sel_{m_row['id_dia'].replace(' ', '_')}_{m_row['km_inicial']:.1f}"
                                col_alvo_txt, col_alvo_chk = st.columns([5, 1])
                                with col_alvo_txt:
                                    st.markdown(
                                        f"   • **📍 km {m_row['km_inicial']:.1f} ao {m_row['km_final']:.1f}** — Score do Índice: `{m_row['score_num']:.2f}`"
                                    )
                                    st.markdown(
                                        f"      ↳ *Itens Sensíveis:* `{m_row['resumo_interf']}`"
                                    )
                                    st.markdown(
                                        f"      ↳ *Coordenadas sugeridas:* `{m_row['coords_str']}`"
                                    )
                                with col_alvo_chk:
                                    st.checkbox(
                                        "Vistoriar Faixa",
                                        key=chk_key,
                                        value=True,
                                    )
                        else:
                            st.caption(
                                "⚠️ Alvos de 1km indisponíveis na memória residual. Clique em 'Calcular Rota' para gerar."
                            )

                        st.write("---")
                        st.markdown(
                            f"🛣️ **Passagens de Nível:** `{len(row['pn_pontos'])}` | "
                            f"🌉 **Pontes sobre Rios:** `{len(row['pontes_pontes'])}` | "
                            f"🏢 **Estruturas/Pátios:** {row['interf_patios']}"
                        )
                        st.caption(
                            f"⚠️ **CPRM:** {row['interf_risco']} | 🌳 **UCs:** {row['interf_uc']}"
                        )
                    st.write("")

                # --- CESTA DE ALVOS SELECIONADOS ---
                st.write("---")
                st.write("### 📦 Cesta de Alvos Selecionados para Campo")

                lista_linhas = []
                if (
                    gdf_micros_wgs84 is not None
                    and not gdf_micros_wgs84.empty
                ):
                    for _, m_row in gdf_micros_wgs84.iterrows():
                        chk_key = f"sel_{m_row['id_dia'].replace(' ', '_')}_{m_row['km_inicial']:.1f}"
                        if st.session_state.get(chk_key, True):
                            lista_linhas.append(
                                {
                                    "trecho": m_row["id_dia"].replace(
                                        "Dia", "Trecho"
                                    ),
                                    "km_inicio": m_row["km_inicial"],
                                    "score": m_row["score_num"],
                                    "interf": m_row["resumo_interf"][:254],
                                    "geometry": m_row["geometry"],
                                }
                            )

                if lista_linhas:
                    st.markdown("##### 🛤️ Faixas de 1 km Selecionadas:")
                    gdf_exportar_linhas = gpd.GeoDataFrame(
                        lista_linhas, crs="EPSG:4326"
                    )
                    st.dataframe(
                        gdf_exportar_linhas[
                            ["trecho", "km_inicio", "score", "interf"]
                        ].rename(
                            columns={
                                "trecho": "Trecho Referência",
                                "km_inicio": "KM Inicial",
                                "score": "Score Risco",
                                "interf": "Fatores Críticos",
                            }
                        ),
                        use_container_width=True,
                        hide_index=True,
                    )

                st.markdown(
                    "##### 📍 Pontos de Parada Específicos (Mapeamento Refinado)"
                )
                st.caption(
                    "Cole abaixo os alvos identificados no QGIS (um por linha, no formato: **latitude, longitude, descrição**). O sistema ordenará e vinculará o trecho/score automaticamente."
                )

                coords_padas_texto = st.text_area(
                    "Lista de Coordenadas (Lat, Lon, Descrição):",
                    placeholder="Exemplo:\n-23.99142, -46.51437, Patio Paratinga\n-23.55052, -46.63330, Base Paulinia",
                    height=120,
                    key="txt_coords_campo",
                )

                lista_pontos_validados = []
                if coords_padas_texto.strip():
                    for linha_raw in coords_padas_texto.split("\n"):
                        if not linha_raw.strip():
                            continue
                        if "," in linha_raw:
                            try:
                                partes = [p.strip() for p in linha_raw.split(",")]
                                if len(partes) < 2:
                                    continue

                                lat_f = float(partes[0])
                                lon_f = float(partes[1])
                                desc_f = (
                                    partes[2]
                                    if len(partes) >= 3
                                    else "Ponto de Inspecao"
                                )

                                ponto_wgs = Point(lon_f, lat_f)
                                gdf_pt_tmp = gpd.GeoDataFrame(
                                    geometry=[ponto_wgs], crs="EPSG:4326"
                                ).to_crs(epsg=5880)
                                ponto_m = gdf_pt_tmp.geometry.iloc[0]

                                if "rota_unificada_m" not in dados:
                                    st.warning(
                                        "⚠️ Clique em 'Calcular Rota' na barra lateral primeiro."
                                    )
                                    st.stop()

                                # Trava de segurança contra coordenadas fora da rota (30 km)
                                dist_real_trilhos_m = dados[
                                    "rota_unificada_m"
                                ].distance(ponto_m)
                                if dist_real_trilhos_m > 30000:
                                    st.error(
                                        f"❌ **Erro de Localização no alvo '{desc_f}':** este ponto está a {dist_real_trilhos_m / 1000:.1f} km fora da rota calculada! Verifique se não esqueceu o sinal de menos (-) na Latitude."
                                    )
                                    continue

                                distancia_linha = dados[
                                    "rota_unificada_m"
                                ].project(ponto_m)

                                gdf_micros = dados.get("gdf_top_micros_wgs84")
                                if (
                                    gdf_micros is not None
                                    and not gdf_micros.empty
                                ):
                                    idx_mais_proximo = (
                                        gdf_micros.geometry.distance(
                                            ponto_wgs
                                        ).idxmin()
                                    )
                                    row_micro = gdf_micros.loc[idx_mais_proximo]
                                    trecho_detectado = row_micro[
                                        "id_dia"
                                    ].replace("Dia", "Trecho")
                                    score_detectado = round(
                                        float(row_micro["score_num"]), 2
                                    )
                                else:
                                    gdf_crono = dados["gdf_cronograma_wgs84"]
                                    idx_mais_proximo = (
                                        gdf_crono.geometry.distance(
                                            ponto_wgs
                                        ).idxmin()
                                    )
                                    row_crono = gdf_crono.loc[idx_mais_proximo]
                                    trecho_detectado = row_crono[
                                        "id_dia"
                                    ].replace("Dia", "Trecho")
                                    score_detectado = round(
                                        float(row_crono["score_num"]), 2
                                    )

                                lista_pontos_validados.append(
                                    {
                                        "geometry": ponto_wgs,
                                        "lat_ref": lat_f,
                                        "lon_ref": lon_f,
                                        "descricao": desc_f[:254],
                                        "trecho": trecho_detectado,
                                        "vulnerab": score_detectado,
                                        "dist_prog": distancia_linha,
                                    }
                                )
                            except ValueError:
                                st.error(
                                    f"⚠️ Formato numérico inválido na linha: `{linha_raw}`. Use padrão decimal."
                                )
                            except Exception as e:
                                st.error(
                                    f"💥 Erro ao processar a linha `{linha_raw}`: {e}"
                                )

                if lista_pontos_validados:
                    lista_pontos_ordenados = sorted(
                        lista_pontos_validados, key=lambda x: x["dist_prog"]
                    )
                    for idx_ord, pt_dict in enumerate(lista_pontos_ordenados):
                        pt_dict["nome_alvo"] = f"Ponto {idx_ord + 1}"

                    gdf_exportar_pontos = gpd.GeoDataFrame(
                        lista_pontos_ordenados, crs="EPSG:4326"
                    )

                    st.markdown(
                        "##### 🎯 Itinerário de Campo Ordenado Consecutivamente:"
                    )
                    st.dataframe(
                        gdf_exportar_pontos[
                            ["nome_alvo", "descricao", "trecho", "vulnerab"]
                        ].rename(
                            columns={
                                "nome_alvo": "Identificador",
                                "descricao": "Descrição",
                                "trecho": "Trecho Vinculado",
                                "vulnerab": "Índice Vulnerabilidade",
                            }
                        ),
                        use_container_width=True,
                        hide_index=True,
                    )

                if lista_linhas or lista_pontos_validados:
                    import contextily as cx
                    import matplotlib.lines as mlines
                    import matplotlib.patches as mpatches
                    import matplotlib.pyplot as plt
                    from reportlab.lib.pagesizes import landscape, letter
                    from reportlab.lib.utils import ImageReader
                    from reportlab.pdfgen import canvas

                    dados_binarios_pdf = None

                    with tempfile.TemporaryDirectory() as tmpdir:
                        if lista_linhas:
                            gdf_linhas_shp = gdf_exportar_linhas.rename(
                                columns={"km_inicio": "km_start"}
                            )
                            gdf_linhas_shp.to_file(
                                os.path.join(tmpdir, "alvos_faixas_via.shp"),
                                driver="ESRI Shapefile",
                            )

                        if lista_pontos_validados:
                            gdf_pontos_shp = gdf_exportar_pontos[
                                [
                                    "nome_alvo",
                                    "descricao",
                                    "trecho",
                                    "vulnerab",
                                    "geometry",
                                ]
                            ].rename(columns={"nome_alvo": "nome"})
                            gdf_pontos_shp.to_file(
                                os.path.join(
                                    tmpdir, "alvos_pontos_inspecao.shp"
                                ),
                                driver="ESRI Shapefile",
                            )
                            st.success(
                                f"🟢 Sucesso! Camada de {len(lista_pontos_validados)} pontos integrada ao Shapefile."
                            )

                            with st.spinner(
                                "Gerando encarte profissional de mapas em PDF..."
                            ):
                                pdf_buffer = io.BytesIO()
                                pdf_canvas = canvas.Canvas(
                                    pdf_buffer, pagesize=landscape(letter)
                                )
                                largura_pdf, altura_pdf = landscape(letter)

                                for _, pt_row in gdf_exportar_pontos.iterrows():
                                    fig, ax = plt.subplots(
                                        figsize=(11, 7), dpi=150
                                    )
                                    gdf_ponto_focal = gpd.GeoDataFrame(
                                        [pt_row], crs="EPSG:4326"
                                    ).to_crs(epsg=3857)
                                    pt_geom_m = gdf_ponto_focal.geometry.iloc[0]

                                    if (
                                        dados.get("ucs_wgs84") is not None
                                        and not dados["ucs_wgs84"].empty
                                    ):
                                        dados["ucs_wgs84"].to_crs(
                                            epsg=3857
                                        ).plot(
                                            ax=ax,
                                            facecolor="none",
                                            edgecolor="white",
                                            hatch="\\",
                                            linewidth=1.0,
                                            alpha=0.8,
                                            zorder=2,
                                        )
                                    if (
                                        dados.get("tis_wgs84") is not None
                                        and not dados["tis_wgs84"].empty
                                    ):
                                        dados["tis_wgs84"].to_crs(
                                            epsg=3857
                                        ).plot(
                                            ax=ax,
                                            facecolor="none",
                                            edgecolor="#8B4513",
                                            hatch="/",
                                            linewidth=1.0,
                                            alpha=0.8,
                                            zorder=2,
                                        )
                                    if (
                                        dados.get("riscos_wgs84") is not None
                                        and not dados["riscos_wgs84"].empty
                                    ):
                                        dados["riscos_wgs84"].to_crs(
                                            epsg=3857
                                        ).plot(
                                            ax=ax,
                                            facecolor="none",
                                            edgecolor="#f1c40f",
                                            hatch=".",
                                            linewidth=0.8,
                                            alpha=0.9,
                                            zorder=2,
                                        )
                                    if (
                                        dados.get("rios_wgs84") is not None
                                        and not dados["rios_wgs84"].empty
                                    ):
                                        dados["rios_wgs84"].to_crs(
                                            epsg=3857
                                        ).plot(
                                            ax=ax,
                                            color="#00d2ff",
                                            linewidth=1.5,
                                            alpha=0.8,
                                            zorder=2,
                                        )
                                    if (
                                        dados.get("acidentes_wgs84") is not None
                                        and not dados["acidentes_wgs84"].empty
                                    ):
                                        gdf_ac_3857 = dados[
                                            "acidentes_wgs84"
                                        ].to_crs(epsg=3857)
                                        ax.scatter(
                                            gdf_ac_3857.geometry.x,
                                            gdf_ac_3857.geometry.y,
                                            color="red",
                                            marker="X",
                                            s=50,
                                            edgecolor="black",
                                            linewidth=0.5,
                                            zorder=4,
                                        )

                                    dados["gdf_cronograma_wgs84"].to_crs(
                                        epsg=3857
                                    ).plot(
                                        ax=ax,
                                        color="black",
                                        linewidth=3.5,
                                        zorder=3,
                                        antialiased=True,
                                    )
                                    dados["gdf_cronograma_wgs84"].to_crs(
                                        epsg=3857
                                    ).plot(
                                        ax=ax,
                                        color="white",
                                        linewidth=1.2,
                                        linestyle="--",
                                        zorder=4,
                                        antialiased=True,
                                    )

                                    ax.scatter(
                                        pt_geom_m.x,
                                        pt_geom_m.y,
                                        color="#ff007f",
                                        s=160,
                                        edgecolor="white",
                                        linewidth=1.5,
                                        zorder=5,
                                    )

                                    ax.set_xlim(
                                        pt_geom_m.x - 1000, pt_geom_m.x + 1000
                                    )
                                    ax.set_ylim(
                                        pt_geom_m.y - 700, pt_geom_m.y + 700
                                    )

                                    try:
                                        cx.add_basemap(
                                            ax,
                                            source=cx.providers.Esri.WorldImagery,
                                            attribution="",
                                        )
                                    except Exception:
                                        pass

                                    ax.get_xaxis().set_visible(False)
                                    ax.get_yaxis().set_visible(False)

                                    itens_legenda = [
                                        mlines.Line2D(
                                            [0],
                                            [0],
                                            color="black",
                                            linewidth=3,
                                            label="Ferrovia (Trilhos)",
                                        ),
                                        mlines.Line2D(
                                            [0],
                                            [0],
                                            color="white",
                                            linewidth=1.2,
                                            linestyle="--",
                                            label="Eixo Central da Via",
                                        ),
                                        mlines.Line2D(
                                            [0],
                                            [0],
                                            marker="o",
                                            color="none",
                                            markerfacecolor="#ff007f",
                                            markeredgecolor="white",
                                            markersize=9,
                                            label="Alvo In Loco Focal",
                                        ),
                                    ]
                                    if (
                                        dados.get("rios_wgs84") is not None
                                        and not dados["rios_wgs84"].empty
                                    ):
                                        itens_legenda.append(
                                            mlines.Line2D(
                                                [0],
                                                [0],
                                                color="#00d2ff",
                                                linewidth=2,
                                                label="Hidrografia (Canais/Rios)",
                                            )
                                        )
                                    if (
                                        dados.get("ucs_wgs84") is not None
                                        and not dados["ucs_wgs84"].empty
                                    ):
                                        itens_legenda.append(
                                            mpatches.Patch(
                                                facecolor="none",
                                                edgecolor="white",
                                                hatch="\\",
                                                label="Unidade de Conservação (Branco)",
                                            )
                                        )
                                    if (
                                        dados.get("tis_wgs84") is not None
                                        and not dados["tis_wgs84"].empty
                                    ):
                                        itens_legenda.append(
                                            mpatches.Patch(
                                                facecolor="none",
                                                edgecolor="#8B4513",
                                                hatch="/",
                                                label="Terra Indígena (Marrom)",
                                            )
                                        )
                                    if (
                                        dados.get("riscos_wgs84") is not None
                                        and not dados["riscos_wgs84"].empty
                                    ):
                                        itens_legenda.append(
                                            mpatches.Patch(
                                                facecolor="none",
                                                edgecolor="#f1c40f",
                                                hatch=".",
                                                label="Área de Risco CPRM (Pontilhado)",
                                            )
                                        )
                                    if (
                                        dados.get("acidentes_wgs84") is not None
                                        and not dados["acidentes_wgs84"].empty
                                    ):
                                        itens_legenda.append(
                                            mlines.Line2D(
                                                [0],
                                                [0],
                                                marker="X",
                                                color="none",
                                                markerfacecolor="red",
                                                markeredgecolor="black",
                                                markersize=7,
                                                label="Acidente Ambiental (IBAMA)",
                                            )
                                        )

                                    leg = ax.legend(
                                        handles=itens_legenda,
                                        loc="lower left",
                                        frameon=True,
                                        facecolor="#1e1e1e",
                                        edgecolor="#555555",
                                        labelcolor="white",
                                        fontsize=7.5,
                                        title="CONVENÇÕES CARTOGRÁFICAS",
                                        title_fontsize=8,
                                    )
                                    plt.setp(
                                        leg.get_title(),
                                        color="white",
                                        weight="bold",
                                    )

                                    ax_inset = ax.inset_axes(
                                        [0.74, 0.68, 0.24, 0.30]
                                    )
                                    dados["gdf_cronograma_wgs84"].to_crs(
                                        epsg=3857
                                    ).plot(
                                        ax=ax_inset,
                                        color="#2c3e50",
                                        linewidth=2.5,
                                        zorder=3,
                                        antialiased=True,
                                    )
                                    gdf_ponto_focal.plot(
                                        ax=ax_inset,
                                        color="#ff007f",
                                        markersize=80,
                                        marker="*",
                                        edgecolor="white",
                                        linewidth=0.8,
                                        zorder=5,
                                    )
                                    ax_inset.set_xlim(
                                        pt_geom_m.x - 50000,
                                        pt_geom_m.x + 50000,
                                    )
                                    ax_inset.set_ylim(
                                        pt_geom_m.y - 50000,
                                        pt_geom_m.y + 50000,
                                    )

                                    try:
                                        cx.add_basemap(
                                            ax_inset,
                                            source=cx.providers.OpenStreetMap.Mapnik,
                                            attribution="",
                                        )
                                    except Exception:
                                        pass

                                    ax_inset.get_xaxis().set_visible(False)
                                    ax_inset.get_yaxis().set_visible(False)
                                    for spine in ax_inset.spines.values():
                                        spine.set_edgecolor("black")
                                        spine.set_linewidth(1.2)

                                    plt.title(
                                        f"📍 {pt_row['nome_alvo']} — {pt_row['descricao']} [{pt_row['lat_ref']:.5f}, {pt_row['lon_ref']:.5f}]\n"
                                        f"Vulnerabilidade Local: {pt_row['vulnerab']} ({pt_row['trecho']})",
                                        fontsize=11,
                                        color="white",
                                        weight="bold",
                                        backgroundcolor="#1e1e1e",
                                        pad=8,
                                        loc="left",
                                    )

                                    fig.patch.set_facecolor("#1e1e1e")
                                    plt.tight_layout()

                                    img_buf = io.BytesIO()
                                    plt.savefig(
                                        img_buf,
                                        format="png",
                                        facecolor=fig.get_facecolor(),
                                        edgecolor="none",
                                        bbox_inches="tight",
                                    )
                                    img_buf.seek(0)
                                    plt.close(fig)

                                    image_reportlab = ImageReader(img_buf)
                                    pdf_canvas.drawImage(
                                        image_reportlab,
                                        15,
                                        15,
                                        width=largura_pdf - 30,
                                        height=altura_pdf - 30,
                                    )
                                    pdf_canvas.showPage()

                                pdf_canvas.save()
                                pdf_buffer.seek(0)
                                dados_binarios_pdf = pdf_buffer.getvalue()

                        caminho_zip = os.path.join(
                            tmpdir, "plano_vistoria_via_prev.zip"
                        )
                        with zipfile.ZipFile(
                            caminho_zip, "w", zipfile.ZIP_DEFLATED
                        ) as zipf:
                            for arquivo_pasta in os.listdir(tmpdir):
                                if not arquivo_pasta.endswith(
                                    (".zip", ".pdf")
                                ):
                                    zipf.write(
                                        os.path.join(tmpdir, arquivo_pasta),
                                        arquivo_pasta,
                                    )

                        with open(caminho_zip, "rb") as f_zip:
                            dados_binarios_zip = f_zip.read()

                    col_down_shp, col_down_pdf = st.columns(2)
                    with col_down_shp:
                        st.download_button(
                            label="📥 Baixar Pacote GIS (Shapefile ZIP)",
                            data=dados_binarios_zip,
                            file_name="planejamento_vistoria_ibama.zip",
                            mime="application/zip",
                            use_container_width=True,
                        )
                    if dados_binarios_pdf is not None:
                        with col_down_pdf:
                            st.download_button(
                                label="📄 Baixar Encarte de Mapas Táticos (PDF)",
                                data=dados_binarios_pdf,
                                file_name="encarte_vistorias_ibama.pdf",
                                mime="application/pdf",
                                use_container_width=True,
                            )
                else:
                    st.info(
                        "💡 Selecione as faixas desejadas acima ou cole uma lista de coordenadas para habilitar o download do pacote de campo."
                    )

            with col_mapa:
                st.write("### 🗺️ Mapa Temático Dinâmico Avançado")

                bbox_box = dados.get("bbox_rota", None)
                m = folium.Map(tiles="OpenStreetMap")
                adicionar_camadas_base_folium(m)

                if bbox_box is not None:
                    m.fit_bounds(
                        [[bbox_box[1], bbox_box[0]], [bbox_box[3], bbox_box[2]]]
                    )
                else:
                    m.location = [-23.55, -46.63]
                    m.zoom_start = 7

                m.add_child(folium.LatLngPopup())

                df_rios = dados.get("rios_wgs84")
                if df_rios is not None and not df_rios.empty:
                    folium.GeoJson(
                        df_rios,
                        name="💧 Hidrografia (Parquet)",
                        show=False,
                        style_function=lambda x: {
                            "color": "#1d70b8",
                            "weight": 2,
                        },
                    ).add_to(m)

                df_ucs = dados.get("ucs_wgs84")
                if df_ucs is not None and not df_ucs.empty:
                    folium.GeoJson(
                        df_ucs,
                        name="🌳 Unidades de Conservação",
                        show=False,
                        style_function=lambda x: {
                            "color": "green",
                            "fillColor": "green",
                            "fillOpacity": 0.15,
                            "weight": 1.2,
                        },
                    ).add_to(m)

                df_tis = dados.get("tis_wgs84")
                if df_tis is not None and not df_tis.empty:
                    folium.GeoJson(
                        df_tis,
                        name="🏹 Terras Indígenas (TI)",
                        show=False,
                        style_function=lambda x: {
                            "color": "#8B4513",
                            "fillColor": "#8B4513",
                            "fillOpacity": 0.18,
                            "weight": 1.2,
                        },
                    ).add_to(m)

                df_riscos = dados.get("riscos_wgs84")
                if df_riscos is not None and not df_riscos.empty:
                    folium.GeoJson(
                        df_riscos,
                        name="⚠️ Áreas de Risco (CPRM)",
                        show=False,
                        style_function=lambda x: {
                            "color": "orange",
                            "fillColor": "yellow",
                            "fillOpacity": 0.18,
                            "weight": 1.2,
                        },
                    ).add_to(m)

                df_rodovias = dados.get("rodovias_wgs84")
                if df_rodovias is not None and not df_rodovias.empty:
                    folium.GeoJson(
                        df_rodovias,
                        name="🛣️ Malha Rodoviária",
                        show=False,
                        style_function=lambda x: {
                            "color": "#707070",
                            "weight": 1.2,
                        },
                    ).add_to(m)

                df_acidentes = dados.get("acidentes_wgs84")
                if df_acidentes is not None and not df_acidentes.empty:
                    folium.GeoJson(
                        df_acidentes,
                        name="💥 Acidentes Ambientais (IBAMA)",
                        show=True,
                        marker=folium.Marker(
                            icon=folium.Icon(
                                color="red", icon="warning", prefix="fa"
                            )
                        ),
                    ).add_to(m)

                df_patios = dados.get("patios_wgs84")
                if df_patios is not None and not df_patios.empty:
                    group_patios = folium.FeatureGroup(
                        name="🏢 Estruturas e Pátios Ferroviários", show=True
                    )
                    for _, p_row in df_patios.iterrows():
                        tipo_log = p_row["tipo_logistico"]
                        if "Oficina" in tipo_log:
                            v_icon, v_color = "wrench", "orange"
                        elif "Terminal" in tipo_log:
                            v_icon, v_color = "cubes", "purple"
                        else:
                            v_icon, v_color = "train", "blue"

                        texto_popup = (
                            f"<div style='font-family: Arial, sans-serif; font-size: 12px; min-width: 200px;'>"
                            f"<h4 style='margin:0 0 5px 0; color:#333;'>🏢 {p_row['nome_exibicao']}</h4>"
                            f"<hr style='margin:5px 0; border:0; border-top:1px solid #ccc;'>"
                            f"<b>📌 Classificação:</b> {tipo_log}<br>"
                            f"<b>🌐 Latitude:</b> {p_row['lat']}<br>"
                            f"<b>🌐 Longitude:</b> {p_row['lon']}</div>"
                        )
                        folium.Marker(
                            location=[p_row["lat"], p_row["lon"]],
                            popup=folium.Popup(texto_popup, max_width=320),
                            tooltip=f"🏢 {p_row['nome_exibicao']} ({tipo_log})",
                            icon=folium.Icon(
                                color=v_color, icon=v_icon, prefix="fa"
                            ),
                        ).add_to(group_patios)
                    group_patios.add_to(m)

                for idx_pt, nome_pt in enumerate(dados["nomes_sequencia"]):
                    coord = dados["coords_cidades"][idx_pt]
                    if idx_pt == 0:
                        folium.Marker(
                            location=coord,
                            tooltip=f"🛫 Origem: {nome_pt}",
                            icon=folium.Icon(
                                color="green", icon="play", prefix="fa"
                            ),
                        ).add_to(m)
                    elif idx_pt == len(dados["nomes_sequencia"]) - 1:
                        folium.Marker(
                            location=coord,
                            tooltip=f"🛬 Destino: {nome_pt}",
                            icon=folium.Icon(
                                color="red", icon="stop", prefix="fa"
                            ),
                        ).add_to(m)
                    else:
                        folium.Marker(
                            location=coord,
                            tooltip=f"📍 Parada {idx_pt}: {nome_pt}",
                            icon=folium.Icon(
                                color="blue", icon="flag", prefix="fa"
                            ),
                        ).add_to(m)

                for _, row in gdf_wgs84.iterrows():
                    cor = row["cor_rgb"]
                    folium.GeoJson(
                        row["geometry"].__geo_interface__,
                        name=f"🛤️ {row['id_dia']}",
                        style_function=lambda x, c=cor: {
                            "color": c,
                            "weight": 5,
                            "opacity": 0.8,
                        },
                    ).add_to(m)

                    for pt in row["pn_pontos"]:
                        folium.CircleMarker(
                            location=pt,
                            radius=4,
                            color="black",
                            fill=True,
                            fill_color="orange",
                            popup="🛣️ Passagem de Nível",
                        ).add_to(m)
                    for pt_rio in row["pontes_pontes"]:
                        folium.CircleMarker(
                            location=pt_rio,
                            radius=4,
                            color="darkblue",
                            fill=True,
                            fill_color="cyan",
                            popup="🌉 Ponte Ferroviária",
                        ).add_to(m)

                if (
                    gdf_micros_wgs84 is not None
                    and not gdf_micros_wgs84.empty
                ):
                    folium.GeoJson(
                        gdf_micros_wgs84,
                        name="🎯 Alvos Críticos de Vistoria (1 km)",
                        show=True,
                        style_function=lambda x: {
                            "color": "#ff007f",
                            "weight": 10,
                            "opacity": 0.95,
                        },
                        tooltip=folium.GeoJsonTooltip(
                            fields=[
                                "id_dia",
                                "km_inicial",
                                "km_final",
                                "score_num",
                            ],
                            aliases=[
                                "Dia: ",
                                "km Inicial: ",
                                "km Final: ",
                                "Score do Alvo: ",
                            ],
                        ),
                    ).add_to(m)

                folium.LayerControl(
                    position="topright", collapsed=False
                ).add_to(m)
                st_folium(
                    m,
                    height=580,
                    use_container_width=True,
                    key="via_prev_map_canvas",
                    returned_objects=["last_object_clicked"],
                )

# =============================================================================
# MODO 2: ATENDIMENTO A ACIDENTES (SIEMA)
# =============================================================================
else:
    if st.sidebar.button(
        "Analisar Sensibilidade do Local", use_container_width=True
    ):
        if "," not in coord_acidente_txt:
            st.error(
                "⚠️ Informe a coordenada no formato: `latitude, longitude` (ex: `-23.97577, -46.63267`)."
            )
        else:
            try:
                partes = [p.strip() for p in coord_acidente_txt.split(",")]
                lat_ac, lon_ac = float(partes[0]), float(partes[1])
                ponto_wgs = Point(lon_ac, lat_ac)

                with st.spinner(
                    "Consultando camadas ambientais no entorno da coordenada..."
                ):
                    gdf_pt_m = gpd.GeoDataFrame(
                        geometry=[ponto_wgs], crs="EPSG:4326"
                    ).to_crs(epsg=5880)
                    buffer_m = gdf_pt_m.buffer(raio_analise_m).iloc[0]
                    buffer_wgs = (
                        gpd.GeoDataFrame(geometry=[buffer_m], crs="EPSG:5880")
                        .to_crs(epsg=4326)
                        .geometry.iloc[0]
                    )

                    bounds = buffer_wgs.bounds
                    margem = 0.05
                    bbox_ac = (
                        bounds[0] - margem,
                        bounds[1] - margem,
                        bounds[2] + margem,
                        bounds[3] + margem,
                    )

                    # Distância até a ferrovia mais próxima
                    dist_ferrovia_km = None
                    if not malha.empty and not (
                        len(malha) == 1
                        and malha.geometry.iloc[0].coords[0] == (0, 0)
                    ):
                        malha_m = malha.to_crs(epsg=5880)
                        dist_ferrovia_km = (
                            malha_m.distance(gdf_pt_m.geometry.iloc[0]).min()
                            / 1000.0
                        )

                    # Carregamento particionado de rios apenas da(s) UF(s) afetada(s)
                    ufs_hit = (
                        estados[estados.intersects(buffer_wgs)]["abbrev_state"]
                        .str.lower()
                        .unique()
                        .tolist()
                    )
                    lista_rios = []
                    for uf in ufs_hit:
                        caminho_rio = f"dados/rios/rios_{uf}.parquet"
                        if os.path.exists(caminho_rio):
                            gdf_r = gpd.read_parquet(caminho_rio)
                            gdf_r = gdf_r[
                                gdf_r.intersects(box(*bbox_ac))
                            ].copy()
                            if not gdf_r.empty:
                                lista_rios.append(gdf_r)
                    rios_ac = (
                        gpd.GeoDataFrame(
                            pd.concat(lista_rios, ignore_index=True),
                            geometry="geometry",
                            crs="EPSG:4326",
                        )
                        if lista_rios
                        else gpd.GeoDataFrame(geometry=[], crs="EPSG:4326")
                    )

                    ucs_ac, _ = carregar_camada_com_telemetria(
                        "dados/unidades_conservacao.parquet", bbox_ac, "UCs"
                    )
                    tis_ac, _ = carregar_camada_com_telemetria(
                        "dados/terras_indigenas.parquet", bbox_ac, "TIs"
                    )
                    riscos_ac, _ = carregar_camada_com_telemetria(
                        "dados/areas_risco.parquet", bbox_ac, "Riscos CPRM"
                    )
                    setores_ac, _ = carregar_camada_com_telemetria(
                        "dados/setores_sp.parquet", bbox_ac, "Setores IBGE"
                    )

                    hit_ucs = (
                        ucs_ac[ucs_ac.intersects(buffer_wgs)]["nome_uc"]
                        .dropna()
                        .unique()
                        .tolist()
                        if not ucs_ac.empty
                        else []
                    )
                    hit_tis = (
                        tis_ac[tis_ac.intersects(buffer_wgs)]["nome_ti"]
                        .dropna()
                        .unique()
                        .tolist()
                        if not tis_ac.empty
                        else []
                    )
                    hit_riscos = (
                        riscos_ac[riscos_ac.intersects(buffer_wgs)][
                            "classe_risco"
                        ]
                        .dropna()
                        .unique()
                        .tolist()
                        if not riscos_ac.empty
                        else []
                    )
                    hit_rios = (
                        rios_ac[rios_ac.intersects(buffer_wgs)]["nome_rio"]
                        .dropna()
                        .unique()
                        .tolist()
                        if not rios_ac.empty
                        else []
                    )
                    count_setores = (
                        len(setores_ac[setores_ac.intersects(buffer_wgs)])
                        if not setores_ac.empty
                        else 0
                    )

                    soma_pesos = w_ti + w_risco + w_uc + w_setores + w_rios
                    n_ti = 10.0 if len(hit_tis) > 0 else 0.0
                    n_uc = 8.0 if len(hit_ucs) > 0 else 0.0
                    n_rio = 5.0 if len(hit_rios) > 0 else 0.0
                    n_risco = (
                        10.0
                        if any("MUITO ALTO" in str(r).upper() for r in hit_riscos)
                        else (
                            6.0
                            if any("ALTO" in str(r).upper() for r in hit_riscos)
                            else 0.0
                        )
                    )
                    n_setor = (
                        8.0
                        if count_setores > 6
                        else (4.0 if count_setores > 2 else 0.0)
                    )

                    score = (
                        (n_ti * w_ti)
                        + (n_risco * w_risco)
                        + (n_uc * w_uc)
                        + (n_setor * w_setores)
                        + (n_rio * w_rios)
                    ) / soma_pesos
                    criticidade = (
                        "CRÍTICA"
                        if score >= 4.5
                        else (
                            "ALTA"
                            if score >= 2.5
                            else ("MÉDIA" if score >= 0.8 else "BAIXA")
                        )
                    )

                    st.session_state.acidente_calculado = {
                        "lat": lat_ac,
                        "lon": lon_ac,
                        "raio_m": raio_analise_m,
                        "ufs": (
                            ", ".join([u.upper() for u in ufs_hit])
                            if ufs_hit
                            else "N/D"
                        ),
                        "score": score,
                        "criticidade": criticidade,
                        "dist_ferrovia_km": dist_ferrovia_km,
                        "hit_ucs": hit_ucs,
                        "hit_tis": hit_tis,
                        "hit_riscos": hit_riscos,
                        "hit_rios": hit_rios,
                        "count_setores": count_setores,
                        "ucs_map": otimizar_camada_para_mapa(
                            ucs_ac, buffer_wgs, "polygon"
                        ),
                        "tis_map": otimizar_camada_para_mapa(
                            tis_ac, buffer_wgs, "polygon"
                        ),
                        "riscos_map": otimizar_camada_para_mapa(
                            riscos_ac, buffer_wgs, "polygon"
                        ),
                        "rios_map": otimizar_camada_para_mapa(
                            rios_ac, buffer_wgs, "line"
                        ),
                    }
            except ValueError:
                st.error(
                    "⚠️ Coordenada inválida. Use números decimais com ponto (ex: `-23.97577, -46.63267`)."
                )
            except Exception as e:
                st.error(f"❌ Falha ao analisar a coordenada: {e}")

    if st.session_state.acidente_calculado is not None:
        ac = st.session_state.acidente_calculado
        msg = (
            f"**Sensibilidade: {ac['criticidade']}** — Score WLC: "
            f"**{ac['score']:.2f}** (Raio: {ac['raio_m']} m | UF: {ac['ufs']})"
        )
        if ac["criticidade"] == "CRÍTICA":
            st.error(f"🔴 {msg}")
        elif ac["criticidade"] == "ALTA":
            st.warning(f"🟠 {msg}")
        elif ac["criticidade"] == "MÉDIA":
            st.info(f"🟡 {msg}")
        else:
            st.success(f"🔵 {msg}")

        c1, c2, c3 = st.columns(3)
        c1.metric("Score de Sensibilidade", f"{ac['score']:.2f}")
        c2.metric(
            "Distância à Ferrovia",
            (
                f"{ac['dist_ferrovia_km']:.2f} km"
                if ac["dist_ferrovia_km"] is not None
                else "N/D"
            ),
        )
        c3.metric("Setores Censitários (raio)", f"{ac['count_setores']}")

        col_info, col_map_ac = st.columns([4, 5])
        with col_info:
            st.write("### 📋 Interferências Identificadas")
            st.markdown(
                f"**🏹 Terras Indígenas:** {', '.join(ac['hit_tis']) if ac['hit_tis'] else 'Nenhuma'}"
            )
            st.markdown(
                f"**🌳 Unidades de Conservação:** {', '.join(ac['hit_ucs']) if ac['hit_ucs'] else 'Nenhuma'}"
            )
            st.markdown(
                f"**⚠️ Áreas de Risco (CPRM):** {', '.join(ac['hit_riscos']) if ac['hit_riscos'] else 'Nenhuma'}"
            )
            st.markdown(
                f"**💧 Hidrografia (Rios):** {', '.join(ac['hit_rios'][:15]) if ac['hit_rios'] else 'Nenhum'}"
            )

        with col_map_ac:
            st.write("### 🗺️ Localização e Entorno")
            m_ac = folium.Map(
                location=[ac["lat"], ac["lon"]],
                zoom_start=14,
                tiles="OpenStreetMap",
            )
            adicionar_camadas_base_folium(m_ac)

            folium.Circle(
                location=[ac["lat"], ac["lon"]],
                radius=ac["raio_m"],
                color="#ff007f",
                fill=True,
                fill_opacity=0.1,
                weight=2,
                tooltip=f"Raio de análise: {ac['raio_m']} m",
            ).add_to(m_ac)
            folium.Marker(
                location=[ac["lat"], ac["lon"]],
                popup=(
                    f"SIEMA: {ac['lat']:.5f}, {ac['lon']:.5f}<br>"
                    f"Score: {ac['score']:.2f} ({ac['criticidade']})"
                ),
                icon=folium.Icon(color="red", icon="warning", prefix="fa"),
            ).add_to(m_ac)

            if ac["rios_map"] is not None:
                folium.GeoJson(
                    ac["rios_map"],
                    name="💧 Hidrografia",
                    style_function=lambda x: {"color": "#1d70b8", "weight": 2},
                ).add_to(m_ac)
            if ac["ucs_map"] is not None:
                folium.GeoJson(
                    ac["ucs_map"],
                    name="🌳 UCs",
                    style_function=lambda x: {
                        "color": "green",
                        "fillColor": "green",
                        "fillOpacity": 0.15,
                        "weight": 1.5,
                    },
                ).add_to(m_ac)
            if ac["tis_map"] is not None:
                folium.GeoJson(
                    ac["tis_map"],
                    name="🏹 Terras Indígenas",
                    style_function=lambda x: {
                        "color": "#8B4513",
                        "fillColor": "#8B4513",
                        "fillOpacity": 0.2,
                        "weight": 1.5,
                    },
                ).add_to(m_ac)
            if ac["riscos_map"] is not None:
                folium.GeoJson(
                    ac["riscos_map"],
                    name="⚠️ Áreas de Risco (CPRM)",
                    style_function=lambda x: {
                        "color": "orange",
                        "fillColor": "yellow",
                        "fillOpacity": 0.2,
                        "weight": 1.5,
                    },
                ).add_to(m_ac)

            folium.LayerControl(
                position="topright", collapsed=False
            ).add_to(m_ac)
            st_folium(
                m_ac,
                height=520,
                use_container_width=True,
                key="viaprev_mapa_acidente",
            )
    else:
        st.info(
            "Informe a coordenada do acidente (SIEMA) na barra lateral e clique em **Analisar Sensibilidade do Local**."
        )
