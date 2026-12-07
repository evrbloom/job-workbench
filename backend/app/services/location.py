from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

CITY_DISTRICTS: dict[str, tuple[str, ...]] = {
    "西安": (
        "新城区",
        "碑林区",
        "莲湖区",
        "灞桥区",
        "未央区",
        "雁塔区",
        "阎良区",
        "临潼区",
        "长安区",
        "高陵区",
        "鄠邑区",
        "蓝田县",
        "周至县",
    ),
    "北京": (
        "东城区",
        "西城区",
        "朝阳区",
        "丰台区",
        "石景山区",
        "海淀区",
        "房山区",
        "通州区",
        "顺义区",
        "昌平区",
        "大兴区",
    ),
    "上海": (
        "黄浦区",
        "徐汇区",
        "长宁区",
        "静安区",
        "普陀区",
        "虹口区",
        "杨浦区",
        "闵行区",
        "宝山区",
        "嘉定区",
        "浦东新区",
    ),
    "杭州": (
        "上城区",
        "拱墅区",
        "西湖区",
        "滨江区",
        "萧山区",
        "余杭区",
        "临平区",
        "钱塘区",
        "富阳区",
        "临安区",
    ),
    "深圳": (
        "罗湖区",
        "福田区",
        "南山区",
        "宝安区",
        "龙岗区",
        "盐田区",
        "龙华区",
        "坪山区",
        "光明区",
    ),
    "成都": (
        "锦江区",
        "青羊区",
        "金牛区",
        "武侯区",
        "成华区",
        "龙泉驿区",
        "新都区",
        "温江区",
        "双流区",
        "郫都区",
    ),
    "南京": ("玄武区", "秦淮区", "建邺区", "鼓楼区", "浦口区", "栖霞区", "雨花台区", "江宁区"),
    "合肥": ("瑶海区", "庐阳区", "蜀山区", "包河区"),
    "重庆": (
        "万州区",
        "涪陵区",
        "渝中区",
        "江北区",
        "沙坪坝区",
        "九龙坡区",
        "南岸区",
        "渝北区",
        "巴南区",
    ),
}


@dataclass(frozen=True)
class NormalizedLocation:
    city: str | None
    district: str | None
    address: str | None


def _clean(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    normalized = unicodedata.normalize("NFKC", value).strip()
    normalized = re.sub(r"\s*点击查看地图\s*", "", normalized)
    return re.sub(r"\s+", " ", normalized).strip() or None


def _city(value: str | None) -> str | None:
    if not value:
        return None
    for city in CITY_DISTRICTS:
        if value in {city, f"{city}市"} or value.startswith(city):
            return city
    return None


def _simple_city(value: str | None) -> str | None:
    if not value:
        return None
    candidate = value.removesuffix("市")
    if (
        len(candidate) <= 4
        and re.fullmatch(r"[\u4e00-\u9fff]+", candidate)
        and not re.search(r"[区县路号]", candidate)
    ):
        return candidate
    return None


def _district(city: str, value: str | None) -> str | None:
    if not value:
        return None
    exact_matches: list[str] = []
    positioned_matches: list[tuple[int, int, str]] = []
    for district in CITY_DISTRICTS[city]:
        short = district.removesuffix("区").removesuffix("县").removesuffix("市")
        if value in {district, short}:
            exact_matches.append(district)
        position = value.find(district)
        if position >= 0:
            positioned_matches.append((position, -len(district), district))
    if exact_matches:
        return max(exact_matches, key=len)
    return min(positioned_matches)[2] if positioned_matches else None


def normalize_location(
    city: str | None,
    district: str | None = None,
    address: str | None = None,
) -> NormalizedLocation:
    """Normalize location fields while preserving any unstructured source address."""

    clean_city = _clean(city)
    clean_district = _clean(district)
    clean_address = _clean(address)
    simple_city = _simple_city(clean_city)
    structured_city = (
        clean_city in CITY_DISTRICTS
        or (clean_city is not None and clean_city.removesuffix("市") in CITY_DISTRICTS)
        or simple_city is not None
    )
    parse_text = clean_address or "".join(part for part in (clean_city, clean_district) if part)
    normalized_city = _city(clean_city) or _city(parse_text) or simple_city
    if normalized_city is None:
        return NormalizedLocation(None, None, parse_text or None)

    normalized_district = None
    if normalized_city in CITY_DISTRICTS:
        normalized_district = _district(normalized_city, clean_district) or _district(
            normalized_city, parse_text
        )

    if not structured_city:
        preserved_address = parse_text
    else:
        address_parts = []
        if clean_district and normalized_district is None:
            address_parts.append(clean_district)
        if clean_address:
            address_parts.append(clean_address)
        preserved_address = "".join(address_parts) or None
    return NormalizedLocation(normalized_city, normalized_district, preserved_address)
