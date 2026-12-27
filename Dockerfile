# Twiggy Genie — single-service Docker image.
# Serves the REST API, the MCP server, and the built Genie frontend all on one
# URL. Multi-stage: build the React frontend, then run the FastAPI backend.

# ---- Stage 1: build the frontend ----
FROM node:20-alpine AS frontend
WORKDIR /genie
COPY genie/package.json genie/package-lock.json ./
RUN npm ci
COPY genie/ ./
RUN npm run build

# ---- Stage 2: backend + served frontend ----
FROM python:3.11-slim
WORKDIR /app

# Install backend dependencies
COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

# Copy backend code and the built frontend
COPY backend/ ./backend/
COPY --from=frontend /genie/dist ./genie/dist

WORKDIR /app/backend

# Seed the DB on first boot, then serve on all interfaces
ENV TWIGGY_DB=/app/backend/twiggy.db
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
