#!/bin/bash
# ========================================================
# Matawas Stories - Script de Inicialização Rápida no Mac
# ========================================================

# Garante que o diretório atual seja o da pasta do script
cd "$(dirname "$0")" || exit 1

# Garante PATH com python3 do Anaconda, Homebrew e sistema
export PATH="/opt/anaconda3/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

PORT=3000
URL="http://localhost:$PORT"

echo "================================================"
echo "    Iniciando Matawas Stories Video Studio      "
echo "================================================"

# Localiza o executável do python3
PYTHON_BIN=""
if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="python3"
elif [ -x "/opt/anaconda3/bin/python3" ]; then
    PYTHON_BIN="/opt/anaconda3/bin/python3"
elif [ -x "/usr/bin/python3" ]; then
    PYTHON_BIN="/usr/bin/python3"
else
    echo "❌ Erro: Python 3 não foi encontrado no seu Mac!"
    echo "Pressione qualquer tecla para sair..."
    read -n 1
    exit 1
fi

# Verifica se o servidor já está respondendo na porta 3000
SERVER_RUNNING=0
if lsof -i :"$PORT" >/dev/null 2>&1; then
    SERVER_RUNNING=1
fi

if [ $SERVER_RUNNING -eq 1 ]; then
    echo "✓ Servidor já está rodando na porta $PORT!"
else
    echo "Iniciando servidor local na porta $PORT..."
    # Executa o servidor em segundo plano desvinculado (não morre ao fechar o Terminal)
    nohup "$PYTHON_BIN" servidor.py > /dev/null 2>&1 &
    
    # Aguarda ativamente o servidor subir na porta 3000 (máximo 6 segundos)
    echo -n "Aguardando servidor iniciar..."
    for i in {1..30}; do
        if lsof -i :"$PORT" >/dev/null 2>&1 || curl -s -I "$URL" >/dev/null 2>&1; then
            SERVER_RUNNING=1
            break
        fi
        sleep 0.2
        echo -n "."
    done
    echo ""
fi

if [ $SERVER_RUNNING -eq 1 ]; then
    echo "✓ Servidor ativo com sucesso em: $URL"
    # Abre o navegador padrão diretamente no localhost:3000
    open "$URL"
    echo ""
    echo "================================================"
    echo "🎉 O estúdio abriu no seu navegador Google Chrome!"
    echo "👉 $URL"
    echo "================================================"
    sleep 2
else
    echo "⚠️ O servidor demorou para responder. Tentando abrir o navegador assim mesmo..."
    open "$URL"
    sleep 3
fi
