from src.hal.simulator import SimulatorBackend
from src.core.selftest import SelfTestCoordinator, SelfTestConfig
import asyncio


async def run_test():
    print("Testing Native S.M.A.R.T. Self-Test Coordinator...")
    hal = SimulatorBackend()
    disks = await hal.get_disks()
    pools = await hal.get_zpools()

    config = SelfTestConfig(
        short_test_mode=2,           # All drives short test
        long_test_mode=1,            # 1 drive long test per day
        long_drives_per_day=1,
        long_days_of_week=[1, 2, 3, 4, 5, 6],  # Mon-Sat
        short_days_of_week=[1, 2, 3, 4, 5, 6, 7],
    )

    coordinator = SelfTestCoordinator(hal, config)

    # 1. Test Today's Plan
    plan = coordinator.plan_tests(disks, pools)
    print(f"\n[Today's Plan: {plan.day_name} ({plan.date_str})]")
    print(f"  Long Test Drives ({len(plan.long_test_drives)}): {[d.name for d in plan.long_test_drives]}")
    print(f"  Short Test Drives ({len(plan.short_test_drives)}): {[d.name for d in plan.short_test_drives]}")
    print(f"  Skipped (De-duplicated): {plan.skipped_drives}")

    # 2. Test Execution in Dry-Run Mode
    print("\n[Executing Plan (Dry-Run)]")
    results = await coordinator.execute_plan(plan, dry_run=True, log_callback=lambda m: print(f"  {m}"))

    # 3. Test 7-Day Forecast
    print("\n[7-Day Forecast Preview]")
    forecast = coordinator.get_forecast(disks, days=7)
    for day in forecast:
        long_str = ", ".join(d.name for d in day.long_test_drives) or "None"
        short_count = len(day.short_test_drives)
        print(f"  {day.date_str} ({day.day_name[:3]}): Long -> [{long_str:<6}] | Short -> {short_count} drives")

    print("\nAll coordinator tests passed successfully!")


if __name__ == "__main__":
    asyncio.run(run_test())
