FROM python:3.12-slim
WORKDIR /srv/app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN chmod +x ./entrypoint.sh
# 风险库与迁移回执都放在 runtime/，由命名卷持久化，重建容器不丢存量。
ENV WORKBENCH_DB=/srv/app/runtime/workbench.sqlite3 \
    RISK_RECEIPT_PATH=/srv/app/runtime/workbench.sqlite3.risk-receipt.json \
    RUN_RISK_MIGRATION=1
VOLUME ["/srv/app/runtime"]
EXPOSE 8000
ENTRYPOINT ["./entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
