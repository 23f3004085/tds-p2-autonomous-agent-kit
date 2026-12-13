FROM python:3.12-slim
RUN useradd --uid 10001 --create-home --shell /sbin/nologin sandbox && \
    apt-get update && apt-get install -y --no-install-recommends nodejs git ca-certificates && \
    rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir numpy pandas scipy sympy duckdb pyarrow openpyxl pyyaml \
    pypdf pdfplumber pillow pytesseract geopy shapely scikit-learn matplotlib seaborn networkx
USER 10001
WORKDIR /work
