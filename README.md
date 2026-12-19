# desktop-lite

Servidor MCP para controlar el escritorio Linux (KDE Plasma / Wayland) mediante XDG Desktop Portal, AT-SPI2 y captura de pantalla, con HUD de voz opcional sobre OpenCode ACP.

## Componentes

- `server.py`: servidor FastMCP `desktop-lite` con las herramientas `run_script`, `ui_tree`, `act_batch`, `look` y `stop`.
- `hud.py`: HUD flotante GTK/layer-shell con modo conversacional continuo, PTT manual, stop, gate semántico y STT local (`whisper-server`) u OpenRouter opcional.
- `wake.py`: VAD, filtro de audio del micrófono y detección de palabra clave.
- `portal_input.py`, `atspi_tree.py`, `delta_capture.py`: captura/entrada vía portal y árbol de accesibilidad.
- `presets/`: scripts ejecutables para acciones concretas (`abrir_app.sh`, `abrir_url.sh`, `buscar_archivo.sh`, `media.sh`, `portapapeles.sh`, `sistema.sh`).
- `bin/`: lanzadores del HUD (`desktop-hud-ptt`, `desktop-hud-stop`).

## Requisitos

- Linux con Wayland/KDE Plasma y PipeWire.
- Python >= 3.12 y [`uv`](https://docs.astral.sh/uv/).
- `ffmpeg`, `pw-cat`, `wpctl`, `gtk-launch`, `xdg-open`, `find` y `sed`.
- Opcional según preset: `wl-copy`/`wl-paste`, `playerctl`, `powerprofilesctl`, `brightnessctl`, `upower`.
- [`opencode`](https://opencode.ai/) con soporte ACP para el HUD y registro del servidor MCP.
- `whisper-server`/`whisper-cli` de whisper.cpp y modelos GGML locales para STT.

## Modelos de voz

Los modelos no se incluyen en el repositorio por tamaño. Coloca los modelos de whisper.cpp en `stt/models/`:

```bash
mkdir -p stt/models
# Ejemplo usando los modelos cuantizados q5_1
# stt/models/ggml-base-q5_1.bin
# stt/models/ggml-small-q5_1.bin
```

El HUD usa por defecto `small-q5_1` local en `whisper-server`; `--stt-model base` o `--stt-backend openrouter` permiten cambiar el backend.

## Instalación

```bash
uv sync
```

En la configuración de OpenCode, registra el servidor MCP local apuntando a `server.py` (ver `~/.config/opencode/opencode.jsonc`), por ejemplo:

```jsonc
{
  "mcp": {
    "servers": {
      "desktop-lite": {
        "type": "local",
        "command": ["uv", "run", "--directory", "/ruta/a/mcp-desktop", "python", "server.py"],
        "codemode": false,
        "protocol": "auto",
        "timeout": 30000
      }
    }
  }
}
```

## Uso del HUD

```bash
# Inicia o alterna PTT
bin/desktop-hud-ptt

# Detiene y cierra el HUD limpiamente
bin/desktop-hud-stop
```

## Credenciales y datos locales

No se versionan credenciales, tokens, `.env`, `auth.json` ni modelos binarios. El HUD obtiene la clave de OpenRouter en memoria desde `OPENROUTER_API_KEY`/`OPENCODE auth export` y el `restore_token` del portal se guarda fuera del repo en `~/.config/desktop-lite/token.json`.
