/* Scan git status --porcelain=v1 -z without allocating a string per path.
 * Return offsets into the caller's buffer. Only Python decodes the selected
 * records and assigns labels. There are no global variables or Git calls. */
#include <stddef.h>
#include <string.h>

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT
#endif

static size_t field_end(const unsigned char *data, size_t size, size_t pos) {
    const unsigned char *end = memchr(data + pos, 0, size - pos);
    return end ? (size_t)(end - data) : size;
}

EXPORT size_t ph_status_window_v1(const unsigned char *data, size_t size,
                                  size_t pos, size_t skip, size_t take, size_t *span) {
    size_t count = 0;
    span[0] = span[1] = size;
    while (pos < size) {
        size_t record = pos;
        size_t end = field_end(data, size, pos);
        pos = end + (end < size);
        if (end - record < 4) continue;
        unsigned char x = data[record], y = data[record + 1];
        if ((x == 'R' || x == 'C' || y == 'R' || y == 'C') && pos < size) {
            end = field_end(data, size, pos);
            pos = end + (end < size);
        }
        if (count >= skip && count - skip < take) {
            if (count == skip) span[0] = record;
            span[1] = pos;
        }
        ++count;
    }
    return count;
}
