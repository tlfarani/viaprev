# Atualização do ViaPrev via GitHub Codespaces

Este pacote contém:
- `viaprev.py`: versão consolidada com:
  - Leitura local de `dados/sedes_municipios.parquet` e `dados/estados_br.parquet` (sem dependência do `geobr`).
  - Mapa base `OpenStreetMap` + alternância para `Satélite (Esri)`.
  - Modo **Planejamento de Vistoria (Rota)** completo (hotspots de 1 km pré-selecionados, validação de 30 km, ordenação topológica, exportação Shapefile ZIP e Encarte PDF paisagem com rachuras esparsas, mini-mapa OSM e coordenadas no cabeçalho).
  - Modo **Atendimento a Acidentes (SIEMA)** para triagem pontual de sensibilidade por coordenada e raio.
  - Consulta opcional aos acidentes ambientais recentes do IBAMA (API REST PAMGIA).
- `requirements.txt`: atualizado sem o pacote `geobr`.

## Como atualizar no Codespace
1. Faça upload e extraia `viaprev.py` e `requirements.txt` na raiz do repositório no Codespace (substituindo os antigos).
2. Mantenha a sua pasta `dados/` intacta (com `malha_ferroviaria.parquet`, `sedes_municipios.parquet`, `estados_br.parquet`, `rios/`, etc.).
3. No terminal do Codespace, execute:
   ```bash
   git add viaprev.py requirements.txt
   git commit -m "Atualiza ViaPrev com modo SIEMA, OSM e pacote consolidado"
   git push origin main
   ```
