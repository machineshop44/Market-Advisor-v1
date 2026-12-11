# Daily 8:30 PM Eastern Market Advisor handoff wake (weekdays + weekends).
$ErrorActionPreference = "Continue"
while ($true) {
  try {
    $tz = [TimeZoneInfo]::FindSystemTimeZoneById("Eastern Standard Time")
    $nowEt = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $tz)
    $candidate = [DateTime]::new($nowEt.Year, $nowEt.Month, $nowEt.Day, 20, 30, 0)
    # A wake that lands a few seconds early must not schedule the same 8:30 again.
    if ($nowEt -ge $candidate.AddMinutes(-2)) { $candidate = $candidate.AddDays(1) }
    $candUtc = [TimeZoneInfo]::ConvertTimeToUtc(
      [DateTime]::SpecifyKind($candidate, [DateTimeKind]::Unspecified), $tz
    )
    $secs = [int][Math]::Max(1, ($candUtc - [DateTime]::UtcNow).TotalSeconds)
    Write-Output ("AGENT_LOOP_WAIT_ma_handoff_audit next={0:yyyy-MM-dd HH:mm} ET sleep_sec={1}" -f $candidate, $secs)
    Start-Sleep -Seconds $secs
    Write-Output 'AGENT_LOOP_TICK_ma_handoff_audit {"prompt":"Check G:\\My Drive\\audits\\latest-handoff.md. The Plex PC must write that file every day including weekends, around 8:00pm ET. If the written time is not today after 8:00pm ET, tell Andrew immediately that the handoff did not run and list the missing dates, so he can make the Plex PC create it. Do not treat a stale file as tonight. If it is today, run the audit. Trust Log evidence over prose. A line is a fill only when status contains Filled. Skip cleared fee bar only on 4-hour close. Tell Andrew the result either way: processed, with the window and whether there was a code change, or not run. If no code change, summarize Part 1 and stop. If DESKTOP FIX and quoted lines support it, implement in this repo, test, bump version, publish installer only, commit, push, report Drive path and SHA256. Do not loosen PDT, weekend crypto mult, overnight crypto buy block, TTP, local >=90 shortcut, ET reauth, or Discord level. Do not edit the installed MarketAdvisor app."}'
  } catch {
    Write-Output ("AGENT_LOOP_ERROR_ma_handoff_audit {0}" -f $_.Exception.Message)
    Start-Sleep -Seconds 60
  }
}
