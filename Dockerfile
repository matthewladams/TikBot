# Use an official Python image
FROM python:3.14-slim

ARG TIKBOT_VERSION=1.96.0
ENV TIKBOT_VERSION=${TIKBOT_VERSION}

# Set the working directory
WORKDIR /usr/src/app

# Copy requirements and install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y ffmpeg curl unzip \
    && rm -rf /var/lib/apt/lists/*

# Install Playwright browser dependencies and Chromium.
RUN python -m playwright install --with-deps chromium

# Install Deno
RUN curl -fsSL https://deno.land/x/install/install.sh | sh \
    && export DENO_INSTALL="/root/.deno" \
    && export PATH="$DENO_INSTALL/bin:$PATH"

ENV DENO_INSTALL="/root/.deno"
ENV PATH="${DENO_INSTALL}/bin:${PATH}"

# Copy only necessary Python scripts
COPY calculator.py .
COPY compressionMessages.py .
COPY dbInteraction.py .
COPY downloader.py .
COPY llm_chat.py .
COPY main.py .
COPY tiktok_embed_fallback.py .
COPY validator.py .
COPY version.py .

# Set the default command to run your app, assuming main.py is the entry point
CMD ["python", "main.py"]
