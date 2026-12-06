# instalar.ps1 - imports the credential and the five workflows into an n8n data folder and publishes them.
# Run it with n8n STOPPED (the CLI writes to the same database). Every n8n command goes through
# arrancar.ps1, so it gets the same environment (127.0.0.1, own data folder, hardened settings).
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\instalar.ps1 -Credential <path>\cred-mock.json
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\instalar.ps1 -DataDir <empty folder> -Credential <file>
#
# Without -Credential no credential is imported. For live runs, import the Anthropic credential first
# with scripts\live_credential.py: the main workflow cannot be published without it.
# After this, start n8n with arrancar.ps1 and call POST /webhook/inbox-triage/setup once
# (eval/run.py does it) to create the data tables.
param(
    [string]$DataDir = (Join-Path (Split-Path $PSScriptRoot -Parent) '.n8n-data'),
    [int]$Port = 5680,
    [string]$Credential = ''
)

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$arrancar = Join-Path $root 'arrancar.ps1'

function Invoke-N8n([string[]]$CliArgs) {
    & $arrancar -DataDir $DataDir -Port $Port -N8nArgs $CliArgs
    if ($LASTEXITCODE -ne 0) { throw "n8n $($CliArgs -join ' ') failed with exit code $LASTEXITCODE" }
}

$listening = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue
if ($listening) { throw "Port $Port is in use: stop n8n before importing." }

if ($Credential) {
    if (-not (Test-Path $Credential)) { throw "Credential file not found: $Credential" }
    Invoke-N8n @('import:credentials', "--input=$Credential")
}

# The error handler goes first: the other workflows name it as their Error Workflow.
$order = @(
    @{ File = 'error-handler.json'; Id = 'inboxTriageErr01'; Publish = $true },
    @{ File = 'setup.json';         Id = 'inboxTriageSetup'; Publish = $true },
    @{ File = 'inbox-triage.json';  Id = 'inboxTriageMain1'; Publish = $true },
    @{ File = 'approve.json';       Id = 'inboxTriageAppr1'; Publish = $true },
    @{ File = 'export.json';        Id = 'inboxTriageExpt1'; Publish = $true }
)
foreach ($wf in $order) {
    Invoke-N8n @('import:workflow', ("--input=" + (Join-Path $root "workflows\$($wf.File)")))
}
# Every workflow is published: without it a webhook URL answers 404, and n8n refuses to run
# an Error Workflow that has no published version (workflow-execution.service.js, 2.18.5).
foreach ($wf in $order | Where-Object { $_.Publish }) {
    Invoke-N8n @('publish:workflow', "--id=$($wf.Id)")
}
Write-Output "Imported and published. Start n8n with arrancar.ps1 (same -DataDir and -Port)."
