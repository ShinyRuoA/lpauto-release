FROM modelscope-registry.cn-beijing.cr.aliyuncs.com/modelscope-repo/python:3.10

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GRADIO_SSR_MODE=False \
    PORT=7860

WORKDIR /home/user/app

COPY requirements.txt /home/user/app/requirements.txt
RUN pip install --no-cache-dir \
    -i https://mirrors.aliyun.com/pypi/simple/ \
    --trusted-host mirrors.aliyun.com \
    -r requirements.txt

COPY . /home/user/app

EXPOSE 7860

ENTRYPOINT ["python", "-u", "bootstrap.py", "--entry", "app.py"]
