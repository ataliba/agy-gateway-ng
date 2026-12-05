FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# instala o Antigravity CLI (agy) via instalador oficial — vai pra /root/.local/bin/agy
# O instalador sempre baixa a versão mais nova, mas o builder cacheia esta camada
# e reaproveita um agy antigo (a 0.7.1 saiu com agy 1.1.5, que não conhecia os
# modelos gemini-3.8). build.sh passa um valor novo a cada build pra invalidar.
ARG AGY_CACHE_BUST=0
RUN echo "cache-bust: ${AGY_CACHE_BUST}" && curl -fsSL https://antigravity.google/cli/install.sh | bash
ENV PATH="/root/.local/bin:${PATH}"

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py tool_calling.py model_catalog.py models.yaml ./

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
