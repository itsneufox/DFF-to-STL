# DFF to STL

[English](README.md) | Português (Brasil)

[![GTA SA](https://img.shields.io/badge/GTA_SA-✔-green.svg)](#requisitos)

Converte modelos RenderWare `.dff` do GTA San Andreas, ou arquivos JSON do ModelExport do open.mp,
em malhas STL ou OBJ, para quando você quer imprimir em 3D alguma coisa do jogo.

> **Aviso:** Muitos modelos exportados **não estão prontos para impressão**. Os assets do jogo podem
> ter bordas abertas, superfícies sem espessura, partes sobrepostas, faces internas, normais
> invertidas ou detalhes pequenos demais para uma impressora de verdade. Sempre confira e
> conserte o STL num editor de malhas ou no fatiador antes de imprimir. Estas ferramentas preservam
> a geometria do jogo e não deixam todo modelo fechado (watertight) automaticamente.

## Requisitos

- Python 3. O parser não tem dependências obrigatórias.
- NumPy, só para o modo voxel opcional.
- Uma instalação do GTA San Andreas, se você for converter modelos direto dos arquivos IMG dele (`--model` e
  os scripts de lote).

## Instalação

```bash
git clone https://github.com/itsneufox/DFF-to-STL.git
cd DFF-to-STL
```

## Uso

### Modelos avulsos

Converter um DFF local:

```bash
python3 dff2print.py --dff path/to/model.dff --output model.stl
```

Converter um DFF a partir de uma URL de download direto:

```bash
python3 dff2print.py --dff-url "$DFF_URL" --scale 1:64 --ground \
  --output model.stl
```

A URL precisa apontar direto para o arquivo DFF, não para uma página que tenha ele.

Para um modelo de uma instalação local do GTA, informe o caminho da instalação:

```bash
python3 dff2print.py --model infernus --game-dir "/path/to/GTA San Andreas" \
  --scale 1:64 --ground --output infernus.stl
```

Use `--json` para um arquivo JSON do ModelExport do open.mp em vez de um DFF, e `--list` (com um
`--pattern '*car*'` opcional) para listar as entradas DFF dos arquivos IMG. `--voxel-pitch` liga o modo
voxel, que voxeliza e engrossa a superfície.

Use `--format obj` para gerar OBJ. Rode `python3 dff2print.py --help` para ver
todas as opções.

### Exportação em lote

O lote de veículos gera um STL sem voxel para cada modelo do catálogo do open.mp, em 1:64:

```bash
GTA_DIR="/path/to/GTA San Andreas"
python3 batch_export.py \
  --catalog /tmp/openmp-models/data/source/catalogs/vehicles.json \
  --game-dir "$GTA_DIR" --archive "$GTA_DIR/models/gta3.img" \
  --scale 1:64 --output-dir output/vehicles
```

O lote de objetos varre os arquivos IMG principal, de interiores, de cutscenes e do SAMP:

```bash
GTA_DIR="/path/to/GTA San Andreas"
python3 batch_objects.py \
  --catalog /tmp/openmp-models/data/source/catalogs/objects.json \
  --game-dir "$GTA_DIR" \
  --scale 1:64 --output-dir output/objects
```

As duas pastas de saída incluem `manifest.csv` e `manifest.json`. Os exportadores
preservam a geometria extraída, filtram os frames internos do DFF que são só de baixo detalhe ou de dano,
e não fazem remesh com voxel. Props muito pequenos podem ficar abaixo do tamanho do bico
de uma impressora comum em 1:64, e as superfícies cruas do jogo ainda podem ter bordas abertas.

O repositório já vem com STLs exportados em `output/vehicles` e `output/objects`.
