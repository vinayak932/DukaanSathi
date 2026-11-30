FROM python:3.11-slim

# Install system dependencies (ffmpeg for audio processing)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first (better layer caching)
COPY requirement.txt .
RUN pip install --no-cache-dir -r requirement.txt

# Copy application code
COPY app.py config.py ./
COPY database/ database/
COPY routes/ routes/
COPY services/ services/
COPY templates/ templates/
COPY migrations/ migrations/

# Create instance directory for SQLite DB and voice profiles
RUN mkdir -p /app/instance/voice_profiles

EXPOSE 5000

# Use Gunicorn WSGI server bound to Render PORT (defaulting to 5000 for local Docker)
ENV FLASK_APP=app.py

CMD ["sh", "-c", "gunicorn --workers 1 --threads 4 --bind 0.0.0.0:${PORT:-5000} --timeout 120 --access-logfile - app:app"]
