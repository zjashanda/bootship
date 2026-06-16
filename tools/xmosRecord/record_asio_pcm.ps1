param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ForwardArgs
)

python -X utf8 "$PSScriptRoot\record_asio_pcm.py" @ForwardArgs
exit $LASTEXITCODE
