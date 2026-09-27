# LocalTube

LocalTube es una interfaz web local para explorar una colección de vídeos descargados con `yt-dlp`. Lee los archivos `*.info.json`, crea un índice SQLite y permite buscar, filtrar, reproducir y abrir los medios guardados. También muestra los vídeos que solo tienen metadatos y permite intentar descargarlos de nuevo.

## Inicio rápido

Necesitas Python 3.10 o posterior y una carpeta con la estructura descrita abajo. `yt-dlp` solo es necesario si quieres descargar medios faltantes desde la interfaz.

```bash
git clone git@github.com:theTendo/localtube.git
cd localtube
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

python app.py --root /ruta/a/tu/coleccion reindex
python app.py --root /ruta/a/tu/coleccion serve
```

Abre <http://127.0.0.1:8090>. La primera orden crea el índice; después puedes actualizarlo desde **Reindex** en la web o ejecutando de nuevo `reindex`.

## Carpeta de medios

La ruta indicada con `--root` debe contener `channels/`, `playlists/` o ambas. Cada subcarpeta es una colección. LocalTube busca archivos `*.info.json` de forma recursiva dentro de ellas y asocia los medios y miniaturas que comparten el mismo nombre base.

```text
coleccion/
├── channels/
│   └── NombreDelCanal/
│       ├── Un_video__dQw4w9WgXcQ.info.json
│       ├── Un_video__dQw4w9WgXcQ.mkv
│       └── Un_video__dQw4w9WgXcQ.jpg
└── playlists/
    └── NombreDeLaLista/
        └── Otro_video__abcdefghijk.info.json
```

Los medios ausentes aparecen en **Missing media**. Desde esa página puedes reintentar una descarga o todas las que coincidan con los filtros. Para ello, LocalTube ejecuta `yt-dlp` en la carpeta de cada colección; puede requerir `ffmpeg`, un entorno JavaScript o cookies según el vídeo.

## Opciones habituales

| Opción | Uso |
| --- | --- |
| `--root RUTA` | Carpeta que contiene `channels/` y `playlists/`. |
| `--db RUTA` | Ubicación del índice SQLite; por defecto, `ytweb.sqlite3` junto a `app.py`. |
| `--host HOST` y `--port PUERTO` | Dirección y puerto del servidor; por defecto, `127.0.0.1:8090`. |
| `--page-size N` | Resultados por página; por defecto, 60. |
| `--include-conflicts` | Incluye archivos marcados como conflictos. |

También puedes usar `YT_ROOT`, `YTWEB_DB` y `YTWEB_PAGE_SIZE` para configurar las rutas y la paginación. Para las descargas, las variables principales son `YT_DLP_BIN`, `YT_DLP_JS_RUNTIMES`, `YT_DLP_COOKIES_FROM_BROWSER`, `YT_DLP_COOKIES_FILE` y `YT_DLP_EXTRACTOR_ARGS`. No guardes cookies ni la base de datos en Git.

## Archivos del proyecto

- `app.py`: indexación, base de datos, servidor web y trabajos de descarga.
- `templates/` y `static/`: páginas, estilos y JavaScript de la interfaz.
- `localtube.service`: ejemplo de servicio systemd con rutas específicas de la instalación original; ajústalas antes de usarlo.

La reindexación reconstruye las tablas del índice SQLite a partir de los archivos de la colección; no borra los medios. La interfaz no tiene autenticación, así que conviene mantenerla en `127.0.0.1` o proteger el acceso si se publica en red.
