"""计算逻辑自检：使用合成8760小时资源曲线，不代表任何实际项目。"""
import numpy as np
from model2 import optimize_engineering_scale, optimize_verification_ratio, simulate_system
from model4_economics import calculate_economics
from model5_carbon import calculate_carbon
from model4_economics import validate_module4_dual_price, validate_module4_three_lifecycle_models
hours = np.arange(8760)
wind = (
    0.25
    + 0.20 * (0.5 + 0.5 * np.sin(2 * np.pi * hours / 8760 * 3 + 0.4))
    + 0.12 * (0.5 + 0.5 * np.sin(2 * np.pi * hours / 168))
)
wind = np.clip(wind / wind.max(), 0, 1)
hour_of_day = hours % 24
season = 0.65 + 0.25 * np.sin(2 * np.pi * hours / 8760 - 1)
solar = np.maximum(0, np.sin(np.pi * (hour_of_day - 6) / 12)) * np.clip(season, 0.2, 1)
solar = solar / solar.max()
target_ton = 50000.0
max_grid = 0.10
max_curtail = 0.20
caps, stats, success, message = optimize_engineering_scale(
    120000, 80000, wind, solar,
    target_ton, max_grid, max_curtail,
    return_series=True,
)
assert stats["nh3_total"] >= target_ton * 1000 - 1
assert stats["grid_rate"] <= max_grid + 1e-5
assert stats["curtail_rate"] <= max_curtail + 1e-5
assert stats["balance_diff"] < 0.1
assert stats["h2_balance_diff"] < 0.01
assert stats["max_power_balance_error"] < 1e-4
assert np.max(stats["arr_p_el"]) <= caps[0] + 1e-5
assert np.min(stats["arr_bat_soc"]) >= -1e-6
assert np.max(stats["arr_bat_soc"]) <= caps[1] + 1e-5
assert np.min(stats["arr_tank_soc"]) >= -1e-6
assert np.max(stats["arr_tank_soc"]) <= caps[2] + 1e-5
wind3, solar3, stats3, success3, message3 = optimize_verification_ratio(
    wind, solar, caps, 120000, 80000,
    target_ton, max_grid, max_curtail,
    return_series=True,
)
assert stats3["nh3_total"] >= target_ton * 1000 - 1
assert stats3["grid_rate"] <= max_grid + 1e-5
assert stats3["curtail_rate"] <= max_curtail + 1e-5
assert stats3["balance_diff"] < 0.1
assert stats3["h2_balance_diff"] < 0.01
econ = calculate_economics(stats3)
carbon = calculate_carbon(wind, solar, stats3)

# 全绿电制氢专项工况：低风光出力时，网电可以供给合成氨负荷，但不得进入电解槽。
low_wind = np.full(8760, 0.01, dtype=float)
low_solar = np.full(8760, 0.01, dtype=float)
full_green_stats = simulate_system(
    [2500.0, 1000.0, 5000.0, 100.0],
    10000.0, 5000.0, low_wind, low_solar,
    full_green_h2=True, max_state_cycles=14, return_series=True,
)
assert full_green_stats["grid_to_el"] <= 1e-6
assert full_green_stats["grid_to_nh3"] > 0
assert full_green_stats["h2_green_compliant"] is True
assert full_green_stats["h2_green_ratio_lower"] >= 1.0 - 1e-9
assert full_green_stats["h2_balance_diff"] < 0.01
assert full_green_stats["balance_diff"] < 0.1
assert full_green_stats["max_power_balance_error"] < 1e-4
assert np.max(full_green_stats["arr_grid_to_el"]) <= 1e-6
assert np.allclose(
    full_green_stats["arr_p_el"],
    full_green_stats["arr_green_to_el"] + full_green_stats["arr_battery_to_el"],
    atol=1e-6,
)
assert abs(
    full_green_stats["grid_buy"]
    - full_green_stats["grid_to_el"]
    - full_green_stats["grid_to_nh3"]
) < 0.1
assert full_green_stats["grid_to_battery"] == 0.0
assert np.allclose(
    full_green_stats["arr_p_nh3"],
    full_green_stats["arr_green_to_nh3"]
    + full_green_stats["arr_battery_to_nh3"]
    + full_green_stats["arr_grid_to_nh3"],
    atol=1e-6,
)

# 全绿电约束同时进入模块二设备寻优和模块三风光反向验证。
feasible_wind = np.full(8760, 0.50, dtype=float)
feasible_solar = np.full(8760, 0.20, dtype=float)
fg_caps, fg_stats, _, _ = optimize_engineering_scale(
    10000.0, 5000.0, feasible_wind, feasible_solar,
    500.0, 0.0, 1.0,
    equipment_bounds=[(5000.0, 10000.0), (0.0, 1000.0), (1000.0, 5000.0), (100.0, 200.0)],
    full_green_h2=True, return_series=False,
)
assert fg_stats["grid_to_el"] <= 1e-6
assert fg_stats["h2_green_compliant"] is True
assert fg_stats["h2_balance_diff"] < 0.01
fg_wind, fg_solar, fg_stats3, _, _ = optimize_verification_ratio(
    feasible_wind, feasible_solar, fg_caps, 10000.0, 5000.0,
    500.0, 0.0, 1.0,
    wind_bounds=(9000.0, 12000.0), solar_bounds=(4000.0, 6000.0),
    full_green_h2=True, return_series=False,
)
assert fg_stats3["grid_to_el"] <= 1e-6
assert fg_stats3["h2_green_compliant"] is True
assert fg_stats3["h2_balance_diff"] < 0.01
print("模块二设备寻优、模块三反向验证均已继承全绿电制氢约束。")

# 非全绿电模式作为对照：在低风光工况下允许网电补充电解槽。
non_green_stats = simulate_system(
    [2500.0, 1000.0, 5000.0, 100.0],
    10000.0, 5000.0, low_wind, low_solar,
    full_green_h2=False, max_state_cycles=12, return_series=False,
)
assert non_green_stats["grid_to_el"] > 0
assert non_green_stats["h2_balance_diff"] < 0.01
assert non_green_stats["balance_diff"] < 0.1

carbon_full_green = calculate_carbon(low_wind, low_solar, full_green_stats)
assert carbon_full_green["full_green_h2_enabled"] is True
assert carbon_full_green["full_green_h2_compliant"] is True
assert carbon_full_green["emissions_grid_to_h2_kg"] <= 1e-6
assert carbon_full_green["emissions_grid_to_nh3_kg"] > 0

print("全绿电制氢专项验证通过：网电未进入电解槽，网电可供给合成氨，氢气及电量平衡闭合。")
print(f"全绿电模式：网电进入电解槽{full_green_stats['grid_to_el']:.8f}kWh；"
      f"网电进入合成氨{full_green_stats['grid_to_nh3']:.2f}kWh；"
      f"制氢绿电比例{full_green_stats['h2_green_ratio_lower']:.2%}。")
print(f"全绿电模式：年产氨{full_green_stats['nh3_total']/1000:.2f}吨；"
      f"氢气物料偏差{full_green_stats['h2_balance_diff']:.8f}kg；"
      f"电量平衡偏差{full_green_stats['balance_diff']:.8f}kWh。")

# 模块四双电价及三套生命周期现金流回归校验。
module4_result = validate_module4_dual_price()
validate_module4_three_lifecycle_models(module4_result)

print("计算逻辑自检通过")
print(f"模块二设备规模：电解槽{caps[0]/1000:.2f}MW，储能{caps[1]/1000:.2f}MWh，"
      f"储氢{caps[2]:.0f}kg，合成氨{caps[3]:.0f}kg/h")
print(f"模块三风光装机：风电{wind3/1000:.2f}MW，光伏{solar3/1000:.2f}MW")
print(f"年产绿氨：{stats3['nh3_total']/1000:.2f}吨")
print(f"下网电率：{stats3['grid_rate']:.3%}；弃电率：{stats3['curtail_rate']:.3%}")
print(f"年度电量平衡偏差：{stats3['balance_diff']:.8f}kWh")
print(f"氢气物料平衡偏差：{stats3['h2_balance_diff']:.8f}kg")
print(f"LCOA：{econ['lcoa_yuan_per_kg']:.4f}元/kg；LCOH：{econ['lcoh_yuan_per_kg']:.4f}元/kg")
print(f"简化边界减排率预判：{carbon['reduction_pct']:.2f}%")
print("注意：以上使用合成资源曲线，仅用于程序逻辑自检。")
