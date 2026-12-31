/* tinypar_cli — CLI-обёрт транскрипции с моделью абзацев tinypar (наряд #866 C.1).
 * Пин эталона: dkaraush/tinyasr @ c2e03f26442ab2e4b9e14c3919a85eede2f86d84
 * (>= ded454fb — лицензия Apache-2.0, проверено на этом SHA).
 *
 * ФАКТ-КОРРЕКЦИЯ наряда (#866 C.5): в апстриме c2e03f26 tinypar — модель ТОЛЬКО
 * разбиения на строки/абзацы (src/tinypar.rs: "0 = space, 1 = \n, 2 = \n\n"),
 * подключаемая к ASR-модели через tinyasr_set_para_file ДО транскрипции.
 * Standalone API «текст -> текст» в C API НЕ экспортируется: модель работает
 * на словах сессии/файла (структура Word с таймингом). Пунктуация и
 * капитализация приходят от ASR-декодера (.tzf), а не от tinypar. Поэтому
 * обёрт — аудио -> расшифровка (с tinypar и без), честное «до/после» на одном
 * входе; сравнение двух прогонов одного WAV — методика C.2.
 *
 * Вход:  tinypar_cli <model.tzf> <vad.onnx> <para.tpar> <input.wav> <lang>
 * Вход WAV: PCM16, mono, 16000 Гц (как tinyasr_cli #864 — другой формат —
 * честный отказ, без ресемплинга).
 * Выход: одна строка JSON (экранирование корректное, в отличие от наивной
 * склейки #864 — с tpar в тексте появляются \n):
 *   {"ok":true,"lang":"en","text":"...\\n\\n...","words":N,"pieces":K,
 *    "audio_s":11.0,"elapsed_s":0.9,"rtf":0.08,"para":true}
 *   {"ok":false,"error":"..."}
 * Ошибки никогда не бросаются: JSON c ok:false и код возврата 0 (№268).
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <time.h>
#include "tinyasr.h"

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static int fail(const char *msg) {
    printf("{\"ok\":false,\"error\":\"%s\"}\n", msg);
    return 0;
}

/* WAV: PCM16 mono 16k -> float[-1,1]. Образец tinyasr_cli #864. */
static int read_wav_pcm16_mono16k(const char *path, float **out, size_t *n_out, double *dur_s) {
    FILE *f = fopen(path, "rb");
    if (!f) return fail("wav: файл не открыт");
    unsigned char hdr[44];
    if (fread(hdr, 1, 44, f) != 44) { fclose(f); return fail("wav: короче 44 байт"); }
    if (memcmp(hdr + 0, "RIFF", 4) || memcmp(hdr + 8, "WAVE", 4)) { fclose(f); return fail("wav: не RIFF/WAVE"); }
    uint16_t fmt = (uint16_t)(hdr[20] | (hdr[21] << 8));
    uint16_t ch = (uint16_t)(hdr[22] | (hdr[23] << 8));
    uint32_t rate = (uint32_t)hdr[24] | ((uint32_t)hdr[25] << 8) | ((uint32_t)hdr[26] << 16) | ((uint32_t)hdr[27] << 24);
    uint16_t bits = (uint16_t)(hdr[34] | (hdr[35] << 8));
    if (fmt != 1 || ch != 1 || rate != 16000 || bits != 16)
        { fclose(f); return fail("wav: ожидается PCM16 mono 16000 Hz (без ресемплинга)"); }
    long data_off = -1; size_t data_len = 0;
    unsigned char cid[4]; uint32_t csz;
    fseek(f, 12, SEEK_SET);
    while (fread(cid, 1, 4, f) == 4 && fread(&csz, 4, 1, f) == 1) {
        if (memcmp(cid, "data", 4) == 0) { data_off = ftell(f); data_len = csz; break; }
        fseek(f, (long)(csz + (csz & 1)), SEEK_CUR);
    }
    if (data_off < 0 || data_len == 0) { fclose(f); return fail("wav: нет data-чанка"); }
    size_t n = data_len / 2;
    int16_t *buf = malloc(data_len);
    if (!buf) { fclose(f); return fail("wav: OOM"); }
    fseek(f, data_off, SEEK_SET);
    if (fread(buf, 1, data_len, f) != data_len) { free(buf); fclose(f); return fail("wav: обрезан"); }
    fclose(f);
    float *pcm = malloc(n * sizeof(float));
    if (!pcm) { free(buf); return fail("wav: OOM"); }
    for (size_t i = 0; i < n; i++) pcm[i] = (float)buf[i] / 32768.0f;
    free(buf);
    *out = pcm; *n_out = n; *dur_s = (double)n / 16000.0;
    return 1;
}

static void json_put(const char *s) {
    putchar('"');
    for (; *s; s++) {
        unsigned char c = (unsigned char)*s;
        if (c == '"') { fputs("\\\"", stdout); continue; }
        if (c == '\\') { fputs("\\\\", stdout); continue; }
        if (c == '\n') { fputs("\\n", stdout); continue; }
        if (c == '\r') { fputs("\\r", stdout); continue; }
        if (c == '\t') { fputs("\\t", stdout); continue; }
        if (c < 0x20) { printf("\\u%04x", c); continue; }
        putchar(c);
    }
    putchar('"');
}

/* Склейка pieces: поле "text" каждого элемента JSON-массива; \n внутри
 * piece сохраняем (это и есть разметка абзацев tinypar). */
static void append_texts(const char *j, char *text, size_t text_cap, size_t *words, size_t *newlines) {
    const char *p = j;
    while ((p = strstr(p, "\"text\"")) != NULL) {
        p += 6;
        const char *q1 = strchr(p, '"');
        if (!q1) break;
        const char *q2 = strchr(q1 + 1, '"'); /* наивный конец: \n внутри piece не встречается — ASR отдаёт слова/фразы одной строкой; разметку \n tinypar вставляет как ОТДЕЛЬНЫЕ слова-события (join), они идут полями тех же pieces */
        if (!q2) break;
        size_t len = (size_t)(q2 - q1 - 1);
        if (len && strlen(text) + len + 2 < text_cap) {
            if (text[0]) strncat(text, " ", text_cap - strlen(text) - 1);
            strncat(text, q1 + 1, len);
            (*words)++;
            for (const char *c = q1 + 1; c < q2; c++) if (*c == '\n') (*newlines)++;
        }
        p = q2 + 1;
    }
}

int main(int argc, char **argv) {
    if (argc < 6)
        return fail("usage: tinypar_cli <model.tzf> <vad.onnx> <para.tpar> <input.wav> <lang>");
    const char *model_path = argv[1], *vad_path = argv[2], *para_path = argv[3];
    const char *wav_path = argv[4], *lang_arg = argv[5];

    char err[512];
    double t0 = now_s();
    tinyasr_models *m = tinyasr_load_file(model_path, vad_path, err, sizeof err);
    if (!m) { printf("{\"ok\":false,\"error\":\"load: %s\"}\n", err); return 0; }
    if (!tinyasr_set_para_file(m, para_path, err, sizeof err)) {
        printf("{\"ok\":false,\"error\":\"para: %s\"}\n", err);
        tinyasr_free(m);
        return 0;
    }

    float *pcm = NULL; size_t n = 0; double dur = 0;
    if (!read_wav_pcm16_mono16k(wav_path, &pcm, &n, &dur)) { tinyasr_free(m); return 0; }

    char lang[32];
    strncpy(lang, lang_arg, sizeof lang - 1); lang[sizeof lang - 1] = 0;
    for (char *c = lang; *c; c++) if (*c >= 'A' && *c <= 'Z') *c += 32; /* коды сравниваются без регистра */

    tinyasr_file *f = tinyasr_file_new(m, lang, 0, err, sizeof err);
    if (!f) { free(pcm); printf("{\"ok\":false,\"error\":\"file_new: %s\"}\n", err); tinyasr_free(m); return 0; }

    size_t chunk = 16000; /* 1 секунда */
    size_t off = 0;
    char text[262144]; text[0] = 0;
    size_t words = 0, pieces = 0, newlines = 0;
    while (off < n) {
        size_t take = (n - off < chunk) ? n - off : chunk;
        tinyasr_file_push(f, pcm + off, take);
        off += take;
        const char *j;
        while ((j = tinyasr_file_next(f)) != NULL) {
            pieces++;
            append_texts(j, text, sizeof text, &words, &newlines);
        }
    }
    tinyasr_file_finish(f);
    const char *j;
    while ((j = tinyasr_file_next(f)) != NULL) {
        pieces++;
        append_texts(j, text, sizeof text, &words, &newlines);
    }
    double elapsed = now_s() - t0;
    printf("{\"ok\":true,\"lang\":\"%s\",\"text\":", lang);
    json_put(text);
    printf(",\"words\":%zu,\"pieces\":%zu,\"newlines\":%zu,\"audio_s\":%.2f,\"elapsed_s\":%.2f,\"rtf\":%.3f,\"para\":true}\n",
           words, pieces, newlines, dur, elapsed, dur > 0 ? elapsed / dur : 0.0);
    tinyasr_file_free(f);
    tinyasr_free(m);
    free(pcm);
    return 0;
}
