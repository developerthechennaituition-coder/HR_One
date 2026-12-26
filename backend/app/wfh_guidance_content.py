"""Text of the WFH Attendance guidance PDF.

Kept in one place so the downloadable guidance matches the WFH Attendance page
(web and Android app). Update this file whenever the page's labels or flow change.

Body format (rendered by app.user_guide_pdf):
- A blank line starts a new paragraph.
- A paragraph whose first line is "Label: text" shows the label in bold.
- Lines starting with "1. " or "- " are kept as separate lines.
"""
from __future__ import annotations

WFH_GUIDANCE_TITLE = "Work From Home (WFH) Attendance Guidance"
WFH_GUIDANCE_INTRO = (
    "How to register your face and WFH location, check in, take breaks, check out and keep GPS "
    "tracking working, on the HRMS website and the HRMS Android app, and what to do when the face "
    "check does not work."
)

WFH_GUIDANCE_SECTIONS: list[tuple[str, str]] = [
    (
        "About WFH Attendance",
        "What it is: WFH Attendance records your working day when you work from an approved place "
        "outside the office. Every check-in and check-out is confirmed by a live face check and a "
        "live GPS reading compared with your registered WFH location.\n\n"
        "Who can use it: The page appears under Attendance → WFH Attendance when HR Admin has enabled "
        "WFH for your account. If the page says WFH is not available, use the normal office attendance "
        "process and contact HR Admin if you need access.\n\n"
        "Where: Use the HRMS website (HTTPS) or the HRMS Android app. The Android app is recommended "
        "because a phone's GPS is more accurate than a laptop and the app can keep GPS tracking running "
        "in the background.",
    ),
    (
        "Before you begin",
        "1. Sign in with your own account. Never share your password, an email verification link or a QR code.\n"
        "2. Turn on Location (GPS) on the device and allow precise location for the browser or the HRMS app.\n"
        "3. Allow camera access when asked. Close other apps that are using the camera.\n"
        "4. Sit facing the camera with the light in front of you (a window or lamp), not behind you, with "
        "your full face visible. Hold the phone or set the laptop at eye level, about an arm's length away.\n"
        "5. Be at your approved WFH place before you register or record attendance.\n"
        "6. Keep the page open and the internet connected until HRMS shows a result.\n\n"
        "Laptops and desktops: They often use Wi-Fi positioning, which may not meet the required "
        "accuracy. If that happens, use the Android app or the QR code option on a phone.",
    ),
    (
        "Section 1 – WFH Permission (today's window)",
        "What it shows: Check-in allowed from, Today's adjusted work window, and Check-out allowed from. "
        "Check In and Check Out are enabled only inside these times.\n\n"
        "Leave and Permission: Approved leave or Permission for today adjusts the window automatically. "
        "First-half leave: check-in opens after the first half ends. Second-half leave: your working day "
        "ends when the second half begins. Full-day leave: WFH check-in is not available today. A "
        "Permission that is not yet approved does not change the schedule.\n\n"
        "Blocked day: If the section shows a reason (for example, today is not an approved WFH day), "
        "Check In stays disabled. Use View details to see today's leave, Permission and weekly-off details.",
    ),
    (
        "Section 1A – Choose WFH Preference Date (Hybrid employees)",
        "When it appears: Only for Hybrid employees whose WFH days are chosen by the employee.\n\n"
        "1. Pick a date inside your approved WFH period in Preferred WFH date.\n"
        "2. Select Submit Preference.\n"
        "3. Check that the date is listed under Selected dates.\n\n"
        "Only selected preference dates can be used for WFH check-in. On other days, use the regular "
        "office attendance process.",
    ),
    (
        "Section 2 – Face registration (one time)",
        "1. In WFH Employee Face and Location Registration, select Register face.\n"
        "2. Read the Before face registration instructions and select I have read the instructions – Continue.\n"
        "3. Allow Location and Camera when your device asks.\n"
        "4. Follow the instruction shown on the camera picture. First, move until your face is inside the "
        "oval and the oval turns green. Then look straight at the camera, slowly turn your head to one side "
        "and back to the camera, then to the other side and back. The capture moves on as soon as it sees "
        "each movement.\n"
        "5. Wait for the success message. Face registration then shows Registered.\n\n"
        "Privacy: HRMS stores a face template for verification. Raw camera frames are not shown or stored "
        "as plain images, and the camera is turned off when capture finishes.\n\n"
        "Reset: Registration is done once. If your face registration needs to be redone, contact HR Admin.",
    ),
    (
        "Section 2 – Location registration (one time)",
        "1. Stand at the place you will work from and select Register location.\n"
        "2. Allow precise location and wait while HRMS gets a fresh reading. Do not close or refresh the page.\n"
        "3. Check that Location registration shows Registered, the Allowed radius (for example 100 metres) "
        "and the GPS accuracy of the reading.\n\n"
        "Verify location: Use Verify location, or Verify check-in readiness, to test that your face is "
        "registered and your current reading is inside an approved WFH area. Live face and GPS checks "
        "still run at check-in.\n\n"
        "Re-register: If the status shows Re-register, HR Admin has reset your location; register it again "
        "from the correct place. If you move to a new WFH address, contact HR Admin first.",
    ),
    (
        "Section 2 – Face registration on your other device (phone or laptop)",
        "Why: A phone camera and a laptop webcam see your face differently. If you registered on a phone and "
        "the face check often fails on your laptop (or the other way round), register your face once more on "
        "that device.\n\n"
        "1. On the device where the face check fails, open WFH Attendance.\n"
        "2. Select Register my face for this laptop (or phone) and follow the same steps as the first "
        "registration.\n"
        "3. The page shows that the registration is waiting for HR Admin approval. HR Admin compares it with "
        "your first registration photo.\n"
        "4. After approval, the face check on that kind of device accepts either registration. Until then it "
        "uses your first registration.\n\n"
        "Rejected: You are notified with HR Admin's remarks and can register again on that device.\n\n"
        "Reset: If HR Admin resets your face registration, the registration for your other device is removed "
        "too.",
    ),
    (
        "Section 3 – Check In",
        "1. Open WFH Attendance and check the date, today's window and your registration status.\n"
        "2. Select Check In, read the instructions and select Continue.\n"
        "3. HRMS reads your live location and opens the camera. Follow the instruction shown on the camera "
        "picture:\n"
        "- Move closer, move back or centre your face until it is inside the oval and the oval turns green. "
        "Too dark or The light is behind you means you should turn towards a light.\n"
        "- Look straight at the camera.\n"
        "- Then do the one action asked for. Your company chooses which: either turn your head slowly to one "
        "side (about a quarter turn) and look straight back at the camera, or blink once, slowly. The "
        "instructions screen tells you which to expect.\n"
        "4. Wait for WFH Attendance – Successfully Completed, then confirm the Check-In time in "
        "Working session history. The whole check usually finishes in under 10 seconds.\n\n"
        "Do not tap Check In repeatedly while a check is running. If a check fails, read the message: it says "
        "what to change (for example, turn a little further, look back at the camera sooner, or face the "
        "light). Then select Try again.\n\n"
        "Older app or slow connection: If the oval does not appear, HRMS uses a short timed capture instead. "
        "Follow the prompt and the countdown shown on the screen.",
    ),
    (
        "Late check-in permission",
        "When the normal check-in window closes, Check In opens a Late Permission form instead of checking "
        "you in.\n\n"
        "1. Review the form. Permission End Time is set automatically to one hour after you selected Check In "
        "and cannot be edited. Select Submit for Approval.\n"
        "2. The request goes to your Reporting Manager, then to your Line Manager for the final decision. "
        "If no Line Manager is assigned, the HOD decides; if there is no HOD, your assigned HR Admin decides.\n"
        "3. The page shows who must approve next. Check In stays disabled until the final approval.\n"
        "4. After approval you can check in until the extended deadline shown on the page. If the "
        "deadline passes, check-in is no longer available for that day.\n\n"
        "Count: Late Permissions This Month (shown in the form) tells you how many late permissions you have "
        "used this month. "
        "An approved late permission is shown as Late Permission in your attendance.",
    ),
    (
        "If the face check keeps failing",
        "Try again: After a failed check, select Try again in the message (or Retry Check In / Retry Check "
        "Out on the page). It goes straight to the camera: the instructions are not shown again and your "
        "location is kept ready for a few minutes, so a retry is quick.\n\n"
        "Manual check-in or check-out: After 3 unsuccessful face checks in a row today for the same action, "
        "the message and the page show Check in manually (or Check out manually).\n"
        "1. Select Check in manually and describe what went wrong (at least 5 characters).\n"
        "2. For a check-out, tick I am finishing my workday, or leave it unticked for a break.\n"
        "3. Select Check in manually. Your live location must still be inside your approved WFH area; only "
        "the face check is replaced.\n"
        "4. You are checked in (or out) straight away. You can work, take breaks and check out as normal. The "
        "page shows that it is waiting for your manager's approval.\n\n"
        "Time recorded: The time of your first unsuccessful try (if it was within the last hour), so a slow "
        "face check never makes you late.\n\n"
        "Approval: The request goes to your Reporting Manager, then to your Line Manager or HOD, with your "
        "reason, your location result, the failed tries and the photo from your last try. If someone in that "
        "chain is missing, it goes on to the next approver, ending with HR Admin.\n\n"
        "If it is rejected: That working session is removed from your attendance. If it was your only session "
        "today, the day is marked Absent. You and HR Admin are notified with the approver's remarks.\n\n"
        "Limit: 3 manual requests per month (the form shows how many you have used). After that, use "
        "face verification, Try another way, or contact HR Admin.\n\n"
        "Fails on one kind of device only? Register your face on that device too (see Face registration on "
        "your other device).",
    ),
    (
        "Breaks and Check Out",
        "Taking a break: Select Check Out. When asked Are you finishing your WFH workday?, select Cancel to "
        "take a break. The page shows Break in progress. Select Check In (with face and location check) when "
        "you resume work. Each check-in/check-out pair is listed as a session in Working session history.\n\n"
        "Finishing the day: Select Check Out and choose OK on the same question. Complete the location and "
        "face check. The page shows Today's WFH workday is complete.\n\n"
        "Check Out is enabled only after check-in and from the Check-out allowed from time. If it is "
        "missing, refresh once and contact HR Admin if the record is still wrong.\n\n"
        "If the face check fails at check-out, the same Try again and Check out manually options apply (see "
        "If the face check keeps failing).",
    ),
    (
        "GPS tracking during WFH (when enabled)",
        "What it shows: The GPS Tracking & Punch Locations card shows the tracking status (inside or outside "
        "the approved location), the active tracking device, the session status and the last location update. "
        "View daily session details shows each session with its verified punch locations.\n\n"
        "One device: Tracking runs on one authorized device. If the page says tracking is active on another "
        "device, continue on that device.\n\n"
        "Offline: Readings taken while the phone is offline are saved on the phone and sent automatically "
        "when the connection returns (shown as GPS sync pending/synchronized).\n\n"
        "Android app: Keep Location on and allow location \"All the time\" for the HRMS app, and do not "
        "restrict its battery use, so tracking continues when the screen is off. Tracking uses location only; "
        "it does not use the camera.",
    ),
    (
        "My location incidents",
        "HRMS records an incident when tracking shows you outside the approved area, when location is turned "
        "off or permission is removed during a session, or when a mock-location app is detected.\n\n"
        "1. Open My location incidents on the WFH Attendance page.\n"
        "2. Use Explain what happened and Send to HR to add your explanation. Your manager and HR Admin see "
        "it before HR decides. You can add explanations until HR Admin decides.\n"
        "3. HR Admin marks the incident Justified by HR or Unjustified by HR, and you are notified.\n\n"
        "Incidents and the daily compliance figures are for review only. They never change your attendance "
        "or payroll automatically.",
    ),
    (
        "Need another way? (email link or QR code)",
        "If this device cannot use its camera or cannot give an accurate location, select Try another way.\n\n"
        "Send secure email link: Opens the same WFH step on another device from your email.\n\n"
        "Use QR code: Scan the code with your phone camera. The code expires after a few minutes and works "
        "once.\n\n"
        "Both options only open the workflow on another device. Face and live-location checks are still "
        "required.",
    ),
    (
        "Common problems and solutions",
        "Location permission denied: Allow location for the HRMS site or app in device settings, turn on "
        "Location services, then reload.\n\n"
        "GPS accuracy insufficient: Turn on precise location, move near a window or open area, connect to "
        "Wi-Fi, and wait for a better reading before retrying.\n\n"
        "Outside approved WFH radius: Move to your registered WFH place. If the approved place has changed, "
        "contact HR Admin; employees cannot override the boundary.\n\n"
        "Location reading is outdated: Retry to get a fresh reading. Set the device date and time to automatic.\n\n"
        "Camera blocked or face not detected: Allow camera access, close other camera apps, improve the "
        "light and keep your whole face inside the oval while you turn.\n\n"
        "HRMS did not see your head turn: Turn your head clearly to the side, about a quarter turn, when the "
        "prompt appears.\n\n"
        "You turned, but were not facing the camera again: After turning, look straight back at the camera "
        "straight away and hold still until it finishes.\n\n"
        "HRMS did not see you blink: Look straight at the camera, then close your eyes fully for a moment and "
        "open them again.\n\n"
        "Your face matched while looking straight, but not while turning: Turn more slowly and only about a "
        "quarter turn, keeping your whole face inside the frame.\n\n"
        "Your face did not clearly match your registered face: Face a light, hold the device at eye level, "
        "and remove a mask or tinted glasses. If it happens on only one kind of device, register your face "
        "on that device. If it keeps happening everywhere, ask HR Admin to reset your face registration.\n\n"
        "Still failing after 3 tries: Use Check in manually or Check out manually (see If the face check keeps "
        "failing).\n\n"
        "Check-in opens later: The page shows WFH check-in opens at a time. Wait for that time.\n\n"
        "Check-in window closed: Submit the late check-in permission form and wait for final approval.\n\n"
        "Attendance is already marked for today: Do not check in again. Contact HR Admin if it is wrong.\n\n"
        "Secure connection required: Open HRMS over HTTPS or use the HRMS Android app.\n\n"
        "Cannot reach the server: Check the internet connection, select Refresh, then retry the action once.",
    ),
    (
        "Security and privacy",
        "- Never share your login, an email verification link or a QR code.\n"
        "- Do not use mock-location apps, VPN location changers, developer tools or edited coordinates. "
        "These are detected and recorded as incidents for HR review.\n"
        "- Use only your own face and your own device.\n"
        "- HRMS records each face check attempt (the step that failed, the message shown, the device type and "
        "match scores, never images) so HR Admin can find and fix recurring problems. Records are kept for "
        "180 days.\n"
        "- A manual check-in or check-out sends the photo from your last try to your approvers. It is stored "
        "encrypted and seen only by them and HR Admin.\n"
        "- No website or app can guarantee the same GPS accuracy on every device. The HRMS server applies "
        "the configured accuracy, freshness and radius checks.",
    ),
    (
        "Getting help from HR Admin",
        "Contact HR Admin when face or location registration cannot be completed, your WFH place changes, "
        "verification keeps failing on every device, you have used all manual requests for the month, Check "
        "In or Check Out stays unavailable, or a record looks wrong.\n\n"
        "Share: your name and employee ID, the attendance date and approximate time, the action you were "
        "doing, the exact message shown, the device and browser or app used, and a screenshot. Do not send "
        "passwords, face photos or exact GPS coordinates.\n\n"
        "The options on the WFH Attendance page depend on your WFH settings, registration, today's schedule "
        "and company rules. Follow the messages shown by HRMS. This guide does not override company policy "
        "or HR Admin decisions.",
    ),
]
