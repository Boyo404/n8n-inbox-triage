# arrancar.ps1 - arranca la n8n instalada (2.18.5) con datos propios de este proyecto.
# Nunca usa ~\.n8n ni herramientas\stack-ia\n8n-ecosystem.config.js.
# Uso:   powershell -NoProfile -ExecutionPolicy Bypass -File .\arrancar.ps1
# Abrir: http://127.0.0.1:5680   (detener: Ctrl+C en esta ventana)
# -DataDir permite otra carpeta de datos (pruebas desechables).
# -N8nArgs corre otro comando de n8n con el mismo entorno (con n8n apagada). Solo desde PowerShell,
#   p. ej. & .\arrancar.ps1 -N8nArgs @('import:workflow','--input=x.json'); con -File llega como una
#   sola cadena. Lo usa scripts\instalar.ps1.
param(
    [string]$DataDir = (Join-Path $PSScriptRoot '.n8n-data'),
    [int]$Port = 5680,
    [string[]]$N8nArgs = @('start')
)

$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

# Limpiar variables heredadas que abren de mas el nodo Code o cambian la base de datos.
Get-ChildItem Env: | Where-Object { $_.Name -like 'NODE_FUNCTION_ALLOW_*' -or $_.Name -like 'DB_*' } |
    ForEach-Object { Remove-Item -Path ("Env:" + $_.Name) }

# Carpeta de datos propia (n8n crea dentro una subcarpeta .n8n con la base y la clave).
$env:N8N_USER_FOLDER = $DataDir

# Solo en esta maquina.
$env:N8N_LISTEN_ADDRESS = '127.0.0.1'
$env:N8N_HOST = '127.0.0.1'
$env:N8N_PORT = "$Port"
$env:N8N_PROTOCOL = 'http'
$env:N8N_SECURE_COOKIE = 'false'
$env:N8N_RUNNERS_BROKER_LISTEN_ADDRESS = '127.0.0.1'

# Sin telemetria ni llamadas a servidores de n8n que no hacen falta.
$env:N8N_DIAGNOSTICS_ENABLED = 'false'
$env:N8N_VERSION_NOTIFICATIONS_ENABLED = 'false'
$env:N8N_TEMPLATES_ENABLED = 'false'
$env:N8N_PERSONALIZATION_ENABLED = 'false'
$env:N8N_HIRING_BANNER_ENABLED = 'false'

# Endurecimiento: sin acceso del nodo Code a variables de entorno; archivos solo en la carpeta del proyecto.
$env:N8N_BLOCK_ENV_ACCESS_IN_NODE = 'true'
$env:N8N_RESTRICT_FILE_ACCESS_TO = $DataDir

# n8n.cmd y no n8n: PowerShell preferiria el shim .ps1, que la politica de ejecucion puede bloquear.
& n8n.cmd @N8nArgs
exit $LASTEXITCODE
