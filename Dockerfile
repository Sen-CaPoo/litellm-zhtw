FROM ghcr.io/berriai/litellm:v1.115.1

ARG LITELLM_UI_LANG=zh-TW
# LiteLLM images run as the unprivileged user 65532 since v1.111, so own the files we clean up.
COPY --chown=65532:65532 zhtw/ /tmp/zhtw/
RUN LITELLM_UI_LANG="$LITELLM_UI_LANG" python /tmp/zhtw/patch_ui.py && rm -rf /tmp/zhtw
