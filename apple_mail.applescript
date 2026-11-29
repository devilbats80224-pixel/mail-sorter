use framework "Foundation"
use scripting additions

on run args
	set operation to item 1 of args
	with timeout of 35 seconds
		tell application id "com.apple.mail"
			set matchingAccounts to {}
			repeat with anAccount in every account
				if (server name of anAccount as text) ends with ".yahoo.com" then
					set end of matchingAccounts to contents of anAccount
				end if
			end repeat
			if (count of matchingAccounts) is not 1 then error "Expected exactly one Yahoo account." number 1701
			set targetAccount to item 1 of matchingAccounts
			set accountIdentifier to id of targetAccount
			if operation is "folders" then
				set rows to {}
				repeat with folderRef in every mailbox of targetAccount
					set folderName to name of folderRef as text
					if my collectable(folderName) then
						set end of rows to {folderName, count of messages of folderRef, unread count of folderRef}
					end if
				end repeat
				return my encodeJSON({accountIdentifier, rows})
			end if
			set folderName to item 2 of args
			if not my collectable(folderName) then error "Excluded mailbox." number 1702
			set selectedBox to mailbox folderName of targetAccount
			if operation is "ids" then
				set allIds to id of every message of selectedBox
				return my encodeJSON({accountIdentifier, count of messages of selectedBox, allIds})
			end if
			if operation is "preview" then
				set lowerBound to (item 3 of args) as integer
				set upperBound to (item 4 of args) as integer
				set beforeIds to id of messages lowerBound thru upperBound of selectedBox
				set subjects to subject of messages lowerBound thru upperBound of selectedBox
				set senders to sender of messages lowerBound thru upperBound of selectedBox
				set reads to read status of messages lowerBound thru upperBound of selectedBox
				set flags to flagged status of messages lowerBound thru upperBound of selectedBox
				set colors to flag index of messages lowerBound thru upperBound of selectedBox
				set afterIds to id of messages lowerBound thru upperBound of selectedBox
				if beforeIds is not afterIds then error "Sample changed during scan." number 1705
				return my encodeJSON({accountIdentifier, beforeIds, subjects, senders, reads, flags, colors})
			end if
			if operation is not "probe" then error "Unknown action." number 1703
			set testMessage to message ((item 3 of args) as integer) of selectedBox
			set messageNumber to id of testMessage
			set subjectText to subject of testMessage as text
			set senderText to sender of testMessage as text
			set readBefore to read status of testMessage
			set flagBefore to flagged status of testMessage
			set colorBefore to flag index of testMessage
			-- Read only a recognizable low-risk sample; never return text to the caller.
			set safeSample to (senderText contains "Coingecko" or senderText contains "Trip.com" or senderText contains "foodpanda")
			set bodyPresent to false
			if safeSample then
				try
					with timeout of 12 seconds
						set bodyPresent to (length of (content of testMessage as text)) > 0
					end timeout
				on error number errorNumber
					if errorNumber is not -1712 then error "Body read failed." number errorNumber
				end try
			end if
			if (id of testMessage) is not messageNumber then error "Probe sample changed." number 1705
			set readAfter to read status of testMessage
			set flagAfter to flagged status of testMessage
			set colorAfter to flag index of testMessage
			return my encodeJSON({messageNumber > 0, subjectText is not "", senderText is not "", safeSample, bodyPresent, readBefore, flagBefore, colorBefore, readBefore = readAfter, flagBefore = flagAfter, colorBefore = colorAfter})
		end tell
	end timeout
end run

on collectable(folderName)
	-- Allow only the account’s recognized system folders and numeric categories.
	ignoring case
		if folderName is in {"INBOX", "Archive", "Sent", "Draft", "Drafts"} then return true
	end ignoring
	return folderName is in {"01 求職與面試", "02 銀行與帳務", "03 投資與交易", "04 AI 與程式開發", "05 帳號與安全", "06 購物與物流", "07 發票與收據", "08 訂閱與會員", "09 電子報與資訊", "10 廣告與促銷", "11 個人與其他", "12 待確認分類"}
end collectable

on encodeJSON(rows)
	set obj to current application's NSArray's arrayWithArray:rows
	set {payload, err} to current application's NSJSONSerialization's dataWithJSONObject:obj options:0 |error|:(reference)
	if payload is missing value then error "Unable to encode Apple Mail result." number 1704
	return (current application's NSString's alloc()'s initWithData:payload encoding:(current application's NSUTF8StringEncoding)) as text
end encodeJSON
