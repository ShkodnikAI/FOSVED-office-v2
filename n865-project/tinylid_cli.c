/* tinylid_cli.c — CLI-обёртка tinylid для наряда #865 (ASR-LID-1), B.1.
 *
 * Вход: WAV (RIFF, PCM16/PCM8/float32, mono/stereo, любой sample rate)
 *       или сырой PCM16LE 16 kHz mono (--raw).
 * Выход: одна строка JSON в stdout.
 *   успех:  {"ok":true,"lang":"en","p":0.87,"no_speech":false,"top":[["en",0.87],...],
 *            "num_languages":78,"speech_s":11.2,"dur_s":11.6,"exact":0}
 *   без речи (только при --vad): {"ok":true,"lang":null,"no_speech":true,...}
 *   отказ:  {"ok":false,"error":"..."}  — контракт №268: тулза не бросает.
 *
 * Модель: models/tinylid.bin (распакованный tinylid.bin.gz), pin tinyasr c2e03f26.
 * Пин обязан быть >= ded454fb (Apache-2.0; до этого GPL-3.0) — наряд #865.
 *
 * Сборка: gcc -O2 tinylid_cli.c -I<path-to-include> -ltinyasr -lm -o tinylid_cli
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <math.h>
#include <stdint.h>
#include "tinylid.h"

static uint8_t *read_file(const char *path, size_t *len_out) {
    FILE *f = fopen(path, "rb");
    if (!f) return NULL;
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    if (sz < 0 || sz > (1L << 30)) { fclose(f); return NULL; } /* <=1 GiB */
    fseek(f, 0, SEEK_SET);
    uint8_t *buf = malloc((size_t)sz ? (size_t)sz : 1);
    if (!buf) { fclose(f); return NULL; }
    if (fread(buf, 1, (size_t)sz, f) != (size_t)sz) {
        free(buf); fclose(f); return NULL;
    }
    fclose(f);
    *len_out = (size_t)sz;
    return buf;
}

/* Минимальный WAV-парсер: RIFF/"WAVE", fmt PCM(1)/float(3), data — в float mono [-1,1]. */
static int wav_load(const char *path, float **audio_out, size_t *n_out,
                    uint32_t *sr_out, char *err, size_t err_len) {
    size_t len = 0;
    uint8_t *b = read_file(path, &len);
    if (!b) { snprintf(err, err_len, "wav: файл не прочитан"); return -1; }
    if (len < 44 || memcmp(b, "RIFF", 4) || memcmp(b + 8, "WAVE", 4)) {
        free(b); snprintf(err, err_len, "wav: не RIFF/WAVE"); return -1;
    }
    size_t pos = 12;
    uint16_t fmt = 0, ch = 0, bits = 0;
    uint32_t rate = 0;
    const uint8_t *data = NULL; size_t data_len = 0;
    while (pos + 8 <= len) {
        const char *id = (const char *)(b + pos);
        uint32_t sz = (uint32_t)b[pos + 4] | ((uint32_t)b[pos + 5] << 8)
                    | ((uint32_t)b[pos + 6] << 16) | ((uint32_t)b[pos + 7] << 24);
        size_t body = pos + 8;
        if (body + sz > len) sz = len - body;
        if (!memcmp(id, "fmt ", 4) && sz >= 16) {
            fmt  = (uint16_t)(b[body] | (b[body + 1] << 8));
            ch   = (uint16_t)(b[body + 2] | (b[body + 3] << 8));
            rate = (uint32_t)b[body + 4] | ((uint32_t)b[body + 5] << 8)
                 | ((uint32_t)b[body + 6] << 16) | ((uint32_t)b[body + 7] << 24);
            bits = (uint16_t)(b[body + 14] | (b[body + 15] << 8));
        } else if (!memcmp(id, "data", 4)) {
            data = b + body; data_len = sz;
        }
        pos = body + sz + (sz & 1);
        if (!memcmp(id, "data", 4)) break;
    }
    if (!data || !ch || !rate || (fmt != 1 && fmt != 3) || (fmt == 1 && bits != 16 && bits != 8)
        || (fmt == 3 && bits != 32)) {
        free(b);
        snprintf(err, err_len, "wav: неподдерживаемый формат (fmt=%u bits=%u)", fmt, bits);
        return -1;
    }
    size_t frames = data_len / ((size_t)(bits / 8) * ch);
    float *out = malloc((frames ? frames : 1) * sizeof(float));
    if (!out) { free(b); snprintf(err, err_len, "OOM"); return -1; }
    for (size_t i = 0; i < frames; i++) {
        float acc = 0.0f;
        for (uint16_t c = 0; c < ch; c++) {
            const uint8_t *s = data + ((size_t)i * ch + c) * (bits / 8);
            float v = 0.0f;
            if (fmt == 1) {
                if (bits == 16) v = (float)(int16_t)((uint16_t)s[0] | ((uint16_t)s[1] << 8)) / 32768.0f;
                else            v = ((int8_t)s[0]) / 128.0f;
            } else {
                float fv; memcpy(&fv, s, 4); v = fv;
            }
            acc += v;
        }
        out[i] = acc / (float)ch;
    }
    free(b);
    *audio_out = out; *n_out = frames; *sr_out = rate;
    return 0;
}

static void json_escape(const char *s) {
    putchar('"');
    for (; *s; s++) {
        if (*s == '"' || *s == '\\') putchar('\\');
        putchar((unsigned char)*s);
    }
    putchar('"');
}

int main(int argc, char **argv) {
    const char *model_path = NULL, *vad_path = NULL, *wav_path = NULL, *cands = NULL;
    int exact = 0, raw16 = 0, topk = 5;
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--model") && i + 1 < argc) model_path = argv[++i];
        else if (!strcmp(argv[i], "--vad") && i + 1 < argc) vad_path = argv[++i];
        else if (!strcmp(argv[i], "--candidates") && i + 1 < argc) cands = argv[++i];
        else if (!strcmp(argv[i], "--exact") && i + 1 < argc) exact = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--topk") && i + 1 < argc) topk = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--raw")) raw16 = 1;
        else wav_path = argv[i];
    }
    if (!model_path || !wav_path) {
        printf("{\"ok\":false,\"error\":\"использование: tinylid_cli --model tinylid.bin [--vad silero_vad.onnx] [--candidates en,ru] [--exact 0|1] [--topk N] [--raw] audio.wav\"}\n");
        return 0; /* контракт №268: не бросаем, код выхода не сигнал ошибки */
    }
    size_t mlen = 0;
    uint8_t *mb = read_file(model_path, &mlen);
    if (!mb) { printf("{\"ok\":false,\"error\":\"модель не прочитана: %s\"}\n", model_path); return 0; }
    TinylidModel *m = tinylid_load(mb, mlen);
    free(mb);
    if (!m) { printf("{\"ok\":false,\"error\":\"tinylid_load: не валидная модель\"}\n"); return 0; }

    int has_vad = 0;
    if (vad_path) {
        size_t vlen = 0;
        uint8_t *vb = read_file(vad_path, &vlen);
        if (!vb) { printf("{\"ok\":false,\"error\":\"vad не прочитан\"}\n"); tinylid_free(m); return 0; }
        has_vad = (tinylid_set_vad(m, vb, vlen) == 0);
        free(vb);
        if (!has_vad) { printf("{\"ok\":false,\"error\":\"tinylid_set_vad: не Silero VAD\"}\n"); tinylid_free(m); return 0; }
    }

    float *audio = NULL; size_t n = 0; uint32_t sr = 16000;
    char err[160] = {0};
    int bad = 0;
    if (raw16) {
        size_t blen = 0;
        uint8_t *b = read_file(wav_path, &blen);
        if (!b) { printf("{\"ok\":false,\"error\":\"raw не прочитан\"}\n"); tinylid_free(m); return 0; }
        n = blen / 2;
        audio = malloc((n ? n : 1) * sizeof(float));
        if (!audio) { free(b); printf("{\"ok\":false,\"error\":\"OOM\"}\n"); tinylid_free(m); return 0; }
        for (size_t i = 0; i < n; i++)
            audio[i] = (float)(int16_t)((uint16_t)b[2 * i] | ((uint16_t)b[2 * i + 1] << 8)) / 32768.0f;
        free(b);
    } else if (wav_load(wav_path, &audio, &n, &sr, err, sizeof err) != 0) {
        bad = 1;
    }
    if (bad) {
        printf("{\"ok\":false,\"error\":");
        json_escape(err);
        printf("}\n");
        tinylid_free(m);
        return 0;
    }

    double dur_s = (double)n / (double)sr;
    uint32_t nlang = tinylid_num_languages(m);

    /* Полное распределение (для top-k) — на всей записи. */
    float *probs = malloc(nlang * sizeof(float));
    int rc_pred = probs ? tinylid_predict(m, audio, n, sr, exact, probs) : -1;

    /* Определение языка — как для tinyasr: с VAD (если есть) и кандидатами. */
    char lang[32] = {0};
    float p = 0.0f;
    int rc = tinylid_detect(m, audio, n, cands, lang, sizeof lang, &p);
    double speech_s = -1.0;
    if (has_vad) {
        float *sp = malloc(n * sizeof(float));
        if (sp) {
            int64_t sn = tinylid_speech(m, audio, n, sp);
            if (sn >= 0) speech_s = (double)sn / 16000.0;
            free(sp);
        }
    }
    (void)rc_pred;

    /* top-k по вероятностям predict. */
    typedef struct { const char *code; float p; } Pair;
    Pair *pairs = malloc(nlang * sizeof(Pair));
    uint32_t np = 0;
    if (probs && rc_pred == 0 && pairs) {
        for (uint32_t i = 0; i < nlang; i++) {
            pairs[np].code = tinylid_language(m, i);
            pairs[np].p = probs[i];
            np++;
        }
        for (uint32_t i = 1; i < np; i++) { /* insertion sort по убыванию p */
            Pair t = pairs[i];
            int32_t j = (int32_t)i - 1;
            while (j >= 0 && pairs[j].p < t.p) { pairs[j + 1] = pairs[j]; j--; }
            pairs[j + 1] = t;
        }
    }
    if (topk > (int)np) topk = (int)np;

    printf("{\"ok\":true,\"lang\":");
    if (rc == 1) json_escape(lang); else printf("null");
    printf(",\"p\":%.4f,\"no_speech\":%s,\"candidates\":",
           (rc == 1) ? (double)p : 0.0, (has_vad && rc == 0) ? "true" : "false");
    if (cands) json_escape(cands); else printf("null");
    printf(",\"num_languages\":%u,\"speech_s\":%.2f,\"dur_s\":%.2f,\"exact\":%d,\"top\":[",
           nlang, speech_s, dur_s, exact);
    for (int i = 0; i < topk; i++) {
        if (i) putchar(',');
        putchar('['); json_escape(pairs[i].code); printf(",%.4f]", (double)pairs[i].p);
    }
    printf("]}\n");
    free(pairs); free(probs); free(audio);
    tinylid_free(m);
    return 0;
}
