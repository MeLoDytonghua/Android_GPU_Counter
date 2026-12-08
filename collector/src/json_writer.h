// 为 main.cpp 构造紧凑的单行 JSON 内容，协议入口负责添加 @AGC 前缀与帧末换行。
// Builds compact single-line JSON for main.cpp. The entry point adds the @AGC prefix and frame newline.
#pragma once

#include "collector.h"

#include <cmath>
#include <iomanip>
#include <locale>
#include <sstream>
#include <string_view>

namespace agc {

// 转义引号、反斜杠和控制字符，使字段中的换行留在同一条协议帧内。
// Escape quotes, backslashes, and control characters to keep embedded newlines inside a single protocol frame.
inline std::string quote(std::string_view text) {
    std::string result = "\"";
    const char* hex = "0123456789abcdef";
    for (size_t i = 0; i < text.size();) {
        const auto c = static_cast<unsigned char>(text[i++]);
        if (c == '"' || c == '\\') {
            result += '\\';
            result += static_cast<char>(c);
        } else if (c < 0x20) {
            result += "\\u00";
            result += hex[c >> 4];
            result += hex[c & 15];
        } else if (c < 0x80) {
            result += static_cast<char>(c);
        } else {
            // 保留合法 UTF-8，用替换字符处理无效输入字节。 / Preserve valid UTF-8 and replace malformed input bytes.
            const size_t n = c >= 0xc2 && c <= 0xdf ? 1 : c >= 0xe0 && c <= 0xef ? 2 :
                             c >= 0xf0 && c <= 0xf4 ? 3 : 0;
            bool valid = n && n <= text.size() - i;
            if (valid) {
                const auto first = static_cast<unsigned char>(text[i]);
                valid = !(c == 0xe0 && first < 0xa0) && !(c == 0xed && first >= 0xa0) &&
                        !(c == 0xf0 && first < 0x90) && !(c == 0xf4 && first >= 0x90);
                for (size_t j = 0; valid && j < n; ++j) {
                    valid = (static_cast<unsigned char>(text[i + j]) & 0xc0) == 0x80;
                }
            }
            if (valid) {
                result.append(text.substr(i - 1, n + 1));
                i += n;
            } else {
                result += "\\ufffd";
            }
        }
    }
    result += '"';
    return result;
}

// 缺失、NaN 和无穷值写为 JSON null。固定 locale 使小数点符合 JSON 语法。
// Emit JSON null for missing, NaN, and infinite values. A fixed locale keeps the decimal separator valid for JSON.
inline std::string json(Number value) {
    if (!value || !std::isfinite(*value)) return "null";
    std::ostringstream out;
    out.imbue(std::locale::classic());
    out << std::setprecision(15) << *value;
    return out.str();
}

inline const char* json(bool value) { return value ? "true" : "false"; }

inline std::string nullable(const std::string& value) {
    return value.empty() ? "null" : quote(value);
}

// field() 接受已编码的 JSON 值，包括嵌套对象。用 string() 处理仍需转义的文本。
// field() accepts encoded JSON values, including nested objects. Use string() for text that still needs escaping.
class Object {
public:
    void field(std::string_view name, std::string_view encoded) {
        if (data_.size() > 1) data_ += ',';
        data_ += quote(name);
        data_ += ':';
        data_ += encoded;
    }
    void string(std::string_view name, std::string_view value) { field(name, quote(value)); }
    void integer(std::string_view name, uint64_t value) { field(name, std::to_string(value)); }
    void boolean(std::string_view name, bool value) { field(name, json(value)); }
    std::string str() const { return data_ + '}'; }
private:
    std::string data_ = "{";
};

} // namespace agc
