FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GRADIO_SSR_MODE=False \
    PORT=7860

WORKDIR /home/user/app

COPY requirements.txt /home/user/app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY . /home/user/app

EXPOSE 7860

ENTRYPOINT ["python", "-u", "bootstrap.py", "--entry", "app.py"]
