# arrancar.ps1 - arranca la n8n instalada (2.49.9) con datos propios de este proyecto.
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

# Barandal (no frontera): solo los comandos de n8n que usa el proyecto, nunca --decrypted,
# y nunca la carpeta vieja ~\.n8n. Quien corre el script tambien puede llamar a n8n.cmd directo.
# n8n guarda sus datos en <DataDir>\.n8n: con -DataDir igual a la carpeta personal usaria ~\.n8n,
# la instalacion vieja (clave expuesta). Se rechazan la carpeta personal y ~\.n8n. Va primero, antes
# de crear nada.
# Ruta resuelta como la ve PowerShell (Set-Location no cambia el directorio de .NET).
$normal = { param($p) $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($p).TrimEnd('\', '/') }
$inicio = & $normal $HOME
$datos = & $normal $DataDir
if ($datos -ieq $inicio -or $datos -ieq (& $normal (Join-Path $HOME '.n8n'))) {
    Write-Output "arrancar.ps1: -DataDir no puede ser la carpeta personal ni ~\.n8n (n8n usaria ~\.n8n, la instalacion vieja)."
    exit 2
}
$permitidos = @('start', 'import:workflow', 'import:credentials', 'publish:workflow',
                'unpublish:workflow', 'list:workflow', 'export:workflow')
if ($N8nArgs.Count -eq 0 -or $permitidos -notcontains $N8nArgs[0]) {
    Write-Output "arrancar.ps1: comando no permitido: '$($N8nArgs -join ' ')'. Permitidos: $($permitidos -join ', ')."
    exit 2
}
if ($N8nArgs | Where-Object { $_ -match '(?i)decrypted' }) {
    Write-Output "arrancar.ps1: --decrypted no se permite (escribiria las credenciales en claro)."
    exit 2
}

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

# Limpiar variables heredadas que abren de mas el nodo Code o cambian la base de datos.
Get-ChildItem Env: | Where-Object { $_.Name -like 'NODE_FUNCTION_ALLOW_*' -or $_.Name -like 'DB_*' } |
    ForEach-Object { Remove-Item -Path ("Env:" + $_.Name) }
# n8n toma la llave del modelo de su credencial cifrada. La variable solo se fija para el proceso
# que importa la credencial (nunca a nivel de usuario o sistema); si aun asi viene heredada, no
# tiene por que llegar al proceso de n8n.
Remove-Item -Path Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue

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
# Sin paquetes comunitarios sin verificar (en 2.49.9 el valor por defecto todavia es true).
$env:N8N_UNVERIFIED_PACKAGES_ENABLED = 'false'

# Endurecimiento: sin acceso del nodo Code a variables de entorno; archivos solo en la carpeta del proyecto.
$env:N8N_BLOCK_ENV_ACCESS_IN_NODE = 'true'
$env:N8N_RESTRICT_FILE_ACCESS_TO = $DataDir

# n8n.cmd y no n8n: PowerShell preferiria el shim .ps1, que la politica de ejecucion puede bloquear.
& n8n.cmd @N8nArgs
exit $LASTEXITCODE
