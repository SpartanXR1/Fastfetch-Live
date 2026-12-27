# Fastfetch Live (`fflive`)

Monitor del sistema en tiempo real para terminal (estilo fastfetch), hecho en Python (stdlib, sin dependencias externas).

Muestra información del sistema y métricas en vivo (CPU, RAM, swap, disco, GPU, red, batería, procesos) con una imagen opcional al lado.

## Características

- Actualización en vivo en terminal (refresco configurable).
- Imagen opcional (protocolos `auto`, `kitty`, `sixel`, `halfblock`).
- Layout responsivo:
  - side-by-side (imagen + info) cuando hay ancho suficiente;
  - modo apilado (imagen arriba, info abajo) en terminal angosta;
  - barras/gráficas más compactas en modo angosto;
  - wrap por palabras (sin partir palabras a la mitad).
- Sin dependencias de Python externas (solo stdlib).
- Empaquetado Flatpak.

## Requisitos

- Linux (lee `/proc`, `/sys`, etc.).
- Python 3.
- Opcional (según funciones): `ffmpeg` (render de imagen sixel/halfblock), `lspci` (info GPU), utilidades del host.

## Uso (local)

Desde el repo:

```bash
python3 fflive.py
```

Opciones:

```bash
python3 fflive.py --help
```

Parámetros principales:

- `-i, --interval` intervalo de refresco en segundos (default: `1.0`)
- `--once` muestra una captura y sale
- `--no-color` desactiva color ANSI
- `--image IMAGE` ruta de imagen (default: `/home/spartan/Descargas/fflive.jpeg`)
- `--no-image` desactiva imagen
- `--protocol {auto,kitty,sixel,halfblock}` protocolo de imagen (default: `auto`)
- `--version` muestra versión

Salir del modo vivo: `ESC` o `q`.

## Flatpak

### Archivos

- Manifiesto: `flatpak/fastfetchlive.yml`
- App ID: `org.fastfetchlive.fflive`
- Desktop entry: `flatpak/org.fastfetchlive.fflive.desktop`
- Metainfo: `flatpak/org.fastfetchlive.fflive.metainfo.xml`
- Icono: `flatpak/org.fastfetchlive.fflive.png`

### Construir

```bash
flatpak-builder --force-clean --state-dir=/tmp/opencode/fflive-state \
  --repo=/tmp/opencode/fflive-repo /tmp/opencode/fflive-build flatpak/fastfetchlive.yml

flatpak build-bundle /tmp/opencode/fflive-repo flatpak/fastfetchlive-X.Y.Z.flatpak org.fastfetchlive.fflive
```

### Instalar bundle

```bash
flatpak install --user -y ./flatpak/fastfetchlive-X.Y.Z.flatpak
```

### Ejecutar

```bash
flatpak run org.fastfetchlive.fflive
flatpak run org.fastfetchlive.fflive --once --no-image
flatpak run org.fastfetchlive.fflive --version
```

## Acceso desde menú y terminal

- **Menú de aplicaciones**: el Flatpak instala un `.desktop` con `Terminal=true`, por lo que "Abrir" lanza una terminal ejecutando `fflive`.
- **Terminal**: el export de Flatpak queda como `org.fastfetchlive.fflive` (si el directorio de exports está en `PATH`).

Para usar un comando corto `fflive` (sin editar rc files), crear un symlink en `~/.local/bin`:

```bash
mkdir -p ~/.local/bin
ln -sf "$(command -v org.fastfetchlive.fflive || echo ~/.local/share/flatpak/exports/bin/org.fastfetchlive.fflive)" ~/.local/bin/fflive

# probar
fflive --version
```

Quitar el comando (sin residuos):

```bash
rm -f ~/.local/bin/fflive
```

Desinstalar Flatpak:

```bash
flatpak uninstall --user org.fastfetchlive.fflive
```

## Versionado y releases

Los empaquetados Flatpak se publican con número de versión (ej. `fastfetchlive-X.Y.Z.flatpak`) y también se actualiza `flatpak/fastfetchlive_oficial.flatpak`.

Publicar release en GitHub (solo asset versionado, no `fastfetchlive_oficial.flatpak`):

```bash
./flatpak/publish-release.sh X.Y.Z "Notas de cambios..."
# o
./flatpak/publish-release.sh X.Y.Z --notes-file /tmp/notas.md
```

## Notas

- En Flatpak se usan wrappers para `ffmpeg` y `lspci` con `flatpak-spawn --host`.
- Dentro del sandbox puede aparecer el aviso de Flatpak sobre `/proc`; la app puede seguir leyendo métricas según permisos disponibles.
- El tamaño de fuente no se controla desde la TUI (depende del emulador de terminal).

## Licencia

MIT (ver `LICENSE`).
