$ErrorActionPreference = 'SilentlyContinue'
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
# UIA rectangles and FromPoint use physical pixels. Match the Win32
# dispatcher on high-DPI desktops before creating any automation client.
try {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class NovaUiaDpi {
    [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
}
"@
    try {
        if (-not [NovaUiaDpi]::SetProcessDpiAwarenessContext([IntPtr]::new(-4))) {
            [void][NovaUiaDpi]::SetProcessDPIAware()
        }
    } catch { [void][NovaUiaDpi]::SetProcessDPIAware() }
} catch {}
Add-Type -AssemblyName WindowsBase
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
function Get-NovaSnapshot($req) {
$hwnd = [IntPtr]::new([int64]$req.hwnd)
if ($hwnd -eq [IntPtr]::Zero) { return @() }
$root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
if ($null -eq $root) { return @() }
$ct = [System.Windows.Automation.ControlType]
$cond = New-Object System.Windows.Automation.OrCondition(
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Button)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Hyperlink)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::MenuItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::TabItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Edit)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::ComboBox)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::CheckBox)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::RadioButton)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Document)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::ListItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::TreeItem)),
    (New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Slider))
)
if (-not [string]::IsNullOrWhiteSpace([string]$req.tab_label)) {
    $selectionType = switch ([string]$req.selection_role) {
        'TabItem' { $ct::TabItem }
        'RadioButton' { $ct::RadioButton }
        'ListItem' { $ct::ListItem }
        default { $null }
    }
    if ($null -eq $selectionType) { return @() }
    $typeCond = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $selectionType)
    $nameCond = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, [string]$req.tab_label, [System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
    $cond = [System.Windows.Automation.AndCondition]::new($typeCond, $nameCond)
}
$items = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$out = New-Object System.Collections.Generic.List[object]
$w = [double]$req.width
$h = [double]$req.height
$ox = [double]$req.offset_x
$oy = [double]$req.offset_y
$valPatId = [System.Windows.Automation.ValuePattern]::Pattern
$togPatId = [System.Windows.Automation.TogglePattern]::Pattern
$selPatId = [System.Windows.Automation.SelectionItemPattern]::Pattern
$secretRe = '(?i)(password|passwd|passcode|contrase|clave|cvv|cvc|\bpin\b|token|secret|otp|2fa|totp|tarjeta|card\s*number)'
foreach ($el in $items) {
    if ($out.Count -ge [int]$req.limit) { break }
    $cur = $el.Current
    $role = ($cur.ControlType.ProgrammaticName -replace '^ControlType\.', '')
    $name = ($cur.Name -replace '\s+', ' ').Trim()
    $help = ($cur.HelpText -replace '\s+', ' ').Trim()
    if ([string]::IsNullOrWhiteSpace($name) -and -not [string]::IsNullOrWhiteSpace($help)) { $name = $help }
    if ([string]::IsNullOrWhiteSpace($name)) { continue }
    if ($cur.IsOffscreen) { continue }
    $r = $cur.BoundingRectangle
    if ($r.Width -lt 6 -or $r.Height -lt 6 -or [double]::IsInfinity($r.Left) -or [double]::IsNaN($r.Left) -or [double]::IsInfinity($r.Width) -or [double]::IsNaN($r.Width) -or [double]::IsInfinity($r.Height) -or [double]::IsNaN($r.Height)) { continue }
    $cx = [int][Math]::Round(((($r.Left - $ox) + $r.Width / 2.0) / $w) * 1000.0)
    $cy = [int][Math]::Round(((($r.Top - $oy) + $r.Height / 2.0) / $h) * 1000.0)
    if ($cx -lt 0 -or $cx -gt 1000 -or $cy -lt 0 -or $cy -gt 1000) { continue }
    $wn = [int][Math]::Max(8, [Math]::Min(500, [int][Math]::Round(($r.Width / $w) * 1000.0)))
    $hn = [int][Math]::Max(8, [Math]::Min(500, [int][Math]::Round(($r.Height / $h) * 1000.0)))
    if ($name.Length -gt 64) { $name = $name.Substring(0, 64) }
    if ($help.Length -gt 48) { $help = $help.Substring(0, 48) }
    $isPw = [bool]$cur.IsPassword -or ($name -match $secretRe) -or ($help -match $secretRe)
    $focused = [bool]$cur.HasKeyboardFocus
    $val = ''
    $isEmpty = $null
    if (-not $isPw) {
        if ($role -in @('Edit', 'ComboBox', 'Document', 'Slider')) {
            $vp = $null
            if ($el.TryGetCurrentPattern($valPatId, [ref]$vp) -and $null -ne $vp) {
                $rawV = ($vp.Current.Value -replace '\s+', ' ').Trim()
                if ($rawV.Length -gt 48) { $rawV = $rawV.Substring(0, 48) }
                $val = $rawV
                $isEmpty = [string]::IsNullOrWhiteSpace($rawV)
            }
        } elseif ($role -eq 'CheckBox') {
            $tp = $null
            if ($el.TryGetCurrentPattern($togPatId, [ref]$tp) -and $null -ne $tp) {
                $val = $tp.Current.ToggleState.ToString().ToLower()
            }
        } elseif ($role -in @('RadioButton', 'TabItem', 'ListItem')) {
            $sp = $null
            if ($el.TryGetCurrentPattern($selPatId, [ref]$sp) -and $null -ne $sp) {
                $val = if ($sp.Current.IsSelected) { 'selected' } else { 'unselected' }
            }
        }
    }
    $rec = @{ name = $name; role = $role; type = $role; x_norm = $cx; y_norm = $cy; w_norm = $wn; h_norm = $hn; enabled = [bool]$cur.IsEnabled }
    if (-not [string]::IsNullOrWhiteSpace($help)) { $rec['help_text'] = $help }
    if ($isPw) { $rec['is_password'] = $true }
    elseif (-not [string]::IsNullOrWhiteSpace($val)) { $rec['value'] = $val }
    if ($null -ne $isEmpty) { $rec['is_empty'] = [bool]$isEmpty }
    if ($focused) { $rec['focused'] = $true }
    $out.Add($rec)
}
return $out.ToArray()
}
# Local text editing returns only state booleans and an ephemeral identity/revision;
# never returns the control's current text to the caller.
function Test-NovaActiveRoot($root) {
    $node = [System.Windows.Automation.AutomationElement]::FocusedElement
    $walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
    for ($i=0; $i -lt 64 -and $null -ne $node; $i++) {
        if ([System.Windows.Automation.Automation]::Compare($node, $root)) { return $true }
        $node = $walker.GetParent($node)
    }
    return $false
}
function Get-NovaEdit($req) {
    $e = $req.edit
    if ([string]$e.action -notin @('inspect','commit','verify')) { return @{ok=$false; reason='invalid_action'} }
    $desired = [string]$e.value
    $multi = [bool]$e.multiline
    $controlCheck = if ($multi) { $desired.Replace("`n", '') } else { $desired }
    if ([string]::IsNullOrWhiteSpace($desired) -or $desired.Length -gt 64 -or $controlCheck -match '[\x00-\x1F]' -or
        ($multi -and (($desired.Split("`n")).Count -ne 2))) { return @{ok=$false; reason='invalid_literal'} }
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]$req.hwnd))
    if ($null -eq $root -or -not (Test-NovaActiveRoot $root)) { return @{ok=$false; reason='window_not_active'} }
    $cond = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)
    if ($multi) {
        $document = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, [System.Windows.Automation.ControlType]::Document)
        $cond = [System.Windows.Automation.OrCondition]::new($cond, $document)
    }
    $items = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    $matches = @()
    foreach ($el in $items) {
        $cur = $el.Current
        if ($cur.IsOffscreen -or $cur.BoundingRectangle.Width -lt 6 -or $cur.BoundingRectangle.Height -lt 6) { continue }
        if ([string]::IsNullOrWhiteSpace([string]$e.label) -or ([string]$cur.Name).Trim() -ieq ([string]$e.label).Trim()) {
            $matches += $el
            if ($matches.Count -gt 1) { return @{ok=$false; reason='ambiguous_field'} }
        }
    }
    if ($matches.Count -ne 1) { return @{ok=$false; reason='missing_field'} }
    $target = $matches[0]
    $cur = $target.Current
    $sensitive = '(?i)(password|passwd|passcode|contrase|clave|cvv|cvc|\bpin\b|token|secret|otp|2fa|totp|tarjeta|card|correo|email|search|buscar|address|direcci[oó]n|mensaje|chat|credit|banco|payment|pago|url)'
    if (-not $cur.IsEnabled -or $cur.IsPassword -or (($cur.Name + ' ' + $cur.HelpText + ' ' + $cur.AutomationId) -match $sensitive)) {
        return @{ok=$false; reason='protected_or_disabled_field'}
    }
    # A bare literal is accepted only for a uniquely identified ordinary text field.
    # An explicit exact field name is still checked against the protected-field denylist.
    if ([string]::IsNullOrWhiteSpace([string]$e.label) -and (($cur.Name + ' ' + $cur.HelpText + ' ' + $cur.AutomationId) -notmatch '(?i)(texto|text|nota|note|borrador|draft|contenido|content|descripcion|description|descripci[oó]n)')) {
        return @{ok=$false; reason='field_purpose_not_clear'}
    }
    if ($desired -match '(?i)(password|contrase|clave|token|secret|cvv|tarjeta|@|https?://|\b(?:envía|enviar|submit|enter|presiona|pulsa)\b)') {
        return @{ok=$false; reason='protected_literal'}
    }
    $vp = $null
    if (-not $target.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern,[ref]$vp) -or $null -eq $vp -or $vp.Current.IsReadOnly) {
        return @{ok=$false; reason='not_editable_value'}
    }
    $identity = ($target.GetRuntimeId() -join ':')
    if ([string]::IsNullOrEmpty($identity)) { return @{ok=$false; reason='missing_identity'} }
    $raw = [string]$vp.Current.Value
    if ($multi) { $raw = $raw.Replace("`r`n", "`n") }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try { $revision = -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($raw)) | ForEach-Object { $_.ToString('x2') }) } finally { $sha.Dispose() }
    $state = if ($raw -ceq $desired) {'equal'} elseif ($raw.Length -eq 0) {'empty'} else {'other'}
    if ($e.action -eq 'inspect') { return @{ok=$true; state=$state; identity=$identity; revision=$revision} }
    if ([string]$e.identity -cne $identity) { return @{ok=$false; reason='field_changed'} }
    if ($e.action -eq 'verify') { return @{ok=$true; state=$state} }
    if ([string]$e.revision -cne $revision -or ($state -eq 'other' -and -not [bool]$e.replace)) { return @{ok=$false; reason='value_changed'} }
    if (-not (Test-NovaActiveRoot $root)) { return @{ok=$false; reason='window_not_active'} }
    if ($state -ne 'equal') {
        $ErrorActionPreference = 'Stop'
        $vp.SetValue($desired)
    }
    return @{ok=$true; attempted=$true}
}
# Explicit checked state or bounded numeric value; no generic Invoke or submit.
function Get-NovaCellValue($cell) {
    $vp = $null
    if ($cell.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern,[ref]$vp) -and $null -ne $vp) {
        $v = [string]$vp.Current.Value
        if ($v.Length -gt 0) { return $v }
    }
    return [string]$cell.Current.Name
}
function Get-NovaTableCell($req) {
    $c=$req.control
    $protected='(?i)(acept|consent|acuerdo|t[eé]rmin|privacidad|confirm|submit|enviar|env[ií]a|share|compart|public|compra|pago|pedido|carrito|checkout|banco|password|contrase|clave|token|secret|tarjeta|correo|email|elimina|borrar|autoriza|permitir)'
    $label=[string]$c.label; $column=[string]$c.column; $keyColumn=[string]$c.key_column; $rowValue=[string]$c.row_value; $desired=[string]$c.value
    if ([string]$c.action -notin @('inspect','commit','verify') -or $desired -notmatch '^-?\d{1,5}$' -or [Math]::Abs([int]$desired) -gt 10000) { return @{ok=$false;reason='invalid_literal'} }
    foreach($v in @($label,$column,$keyColumn,$rowValue)) { if ([string]::IsNullOrWhiteSpace($v) -or $v -match $protected) { return @{ok=$false;reason='protected_or_missing_label'} } }
    if($column -ieq $keyColumn) { return @{ok=$false;reason='key_column_is_target'} }
    $root=[System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]$req.hwnd))
    if($null -eq $root -or -not (Test-NovaActiveRoot $root)){return @{ok=$false;reason='window_not_active'}}
    $ct=[System.Windows.Automation.ControlType]; $ae=[System.Windows.Automation.AutomationElement]
    $types=[System.Windows.Automation.OrCondition]::new(
        [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty,$ct::Table),
        [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty,$ct::DataGrid))
    $name=[System.Windows.Automation.PropertyCondition]::new($ae::NameProperty,$label,[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
    $cond=[System.Windows.Automation.AndCondition]::new($types,$name)
    $tables=@($root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$cond) | Where-Object {-not $_.Current.IsOffscreen})
    if($tables.Count -ne 1){return @{ok=$false;reason='missing_or_ambiguous_table'}}
    $table=$tables[0]
    if(-not $table.Current.IsEnabled -or (($table.Current.Name+' '+$table.Current.HelpText+' '+$table.Current.AutomationId) -match $protected)){return @{ok=$false;reason='protected_or_disabled_table'}}
    $grid=$null; $tp=$null
    if(-not $table.TryGetCurrentPattern([System.Windows.Automation.GridPattern]::Pattern,[ref]$grid) -or -not $table.TryGetCurrentPattern([System.Windows.Automation.TablePattern]::Pattern,[ref]$tp)){return @{ok=$false;reason='missing_table_patterns'}}
    $rows=$grid.Current.RowCount; $cols=$grid.Current.ColumnCount
    if($rows -lt 1 -or $rows -gt 50 -or $cols -lt 2 -or $cols -gt 20){return @{ok=$false;reason='table_outside_bounded_scope'}}
    $headers=@($tp.Current.GetColumnHeaders())
    if($headers.Count -ne $cols){return @{ok=$false;reason='unverifiable_column_order'}}
    $keyIndex=-1; $targetIndex=-1
    for($i=0;$i -lt $headers.Count;$i++){
        $header=[string]$headers[$i].Current.Name
        if($header -ieq $keyColumn){if($keyIndex -ne -1){return @{ok=$false;reason='ambiguous_key_column'}};$keyIndex=$i}
        if($header -ieq $column){if($targetIndex -ne -1){return @{ok=$false;reason='ambiguous_target_column'}};$targetIndex=$i}
    }
    if($keyIndex -lt 0 -or $targetIndex -lt 0){return @{ok=$false;reason='missing_column'}}
    $rowIndex=-1
    for($i=0;$i -lt $rows;$i++){
        $key=$grid.GetItem($i,$keyIndex)
        if($null -eq $key -or $key.Current.IsPassword -or $key.Current.IsOffscreen){return @{ok=$false;reason='unverifiable_row_key'}}
        if((Get-NovaCellValue $key) -ceq $rowValue){
            if($rowIndex -ne -1){return @{ok=$false;reason='ambiguous_row'}}
            $rowIndex=$i
        }
    }
    if($rowIndex -lt 0){return @{ok=$false;reason='missing_row'}}
    $target=$grid.GetItem($rowIndex,$targetIndex)
    if($null -eq $target -or $target.Current.IsPassword -or $target.Current.IsOffscreen -or -not $target.Current.IsEnabled){return @{ok=$false;reason='protected_or_disabled_cell'}}
    $gi=$null;$vp=$null
    if(-not $target.TryGetCurrentPattern([System.Windows.Automation.GridItemPattern]::Pattern,[ref]$gi) -or $gi.Current.Row -ne $rowIndex -or $gi.Current.Column -ne $targetIndex -or
        -not $target.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern,[ref]$vp) -or $vp.Current.IsReadOnly){return @{ok=$false;reason='unverifiable_cell'}}
    $rawValue=[string]$vp.Current.Value
    # Qt ordinary tables expose the displayed cell text in Name, not Value. Do not
    # use that fallback for arbitrary providers that could hide a formula.
    if ($rawValue.Length -eq 0 -and -not ($table.Current.FrameworkId -eq 'Qt' -and $table.Current.ClassName -eq 'QTableWidget')) {
        return @{ok=$false;reason='underlying_cell_value_unavailable'}
    }
    $raw=Get-NovaCellValue $target
    if($raw -notmatch '^-?\d{1,9}$'){return @{ok=$false;reason='non_numeric_previous_cell'}}
    $identity=(($table.GetRuntimeId() -join ':') + '|' + ($target.GetRuntimeId() -join ':'))
    $sha=[System.Security.Cryptography.SHA256]::Create()
    try{$revision=-join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($raw)) | ForEach-Object {$_.ToString('x2')})}finally{$sha.Dispose()}
    $state=if($raw -ceq $desired){'equal'}else{'other'}
    if($c.action -eq 'inspect'){return @{ok=$true;state=$state;identity=$identity;revision=$revision}}
    if([string]$c.identity -cne $identity){return @{ok=$false;reason='cell_changed'}}
    if($c.action -eq 'verify'){return @{ok=$true;state=$state}}
    if([string]$c.revision -cne $revision){return @{ok=$false;reason='value_changed'}}
    if(-not (Test-NovaActiveRoot $root)){return @{ok=$false;reason='window_not_active'}}
    if($state -ne 'equal'){$ErrorActionPreference='Stop';$vp.SetValue($desired)}
    return @{ok=$true;attempted=$true}
}

function Test-NovaTemporalLiteral([string]$role,[string]$value) {
    $culture = [Globalization.CultureInfo]::InvariantCulture
    $parsed = [DateTime]::MinValue
    if ($role -eq 'DateField') {
        if ($value -notmatch '^[0-9]{2}/[0-9]{2}/(?:19[0-9]{2}|20[0-9]{2}|2100)$') { return $false }
        return [DateTime]::TryParseExact($value,'dd/MM/yyyy',$culture,[Globalization.DateTimeStyles]::None,[ref]$parsed)
    }
    if ($role -eq 'TimeField') {
        if ($value -notmatch '^[0-9]{2}:[0-9]{2}$') { return $false }
        return [DateTime]::TryParseExact($value,'HH:mm',$culture,[Globalization.DateTimeStyles]::None,[ref]$parsed)
    }
    return $false
}
function Get-NovaTemporal($req) {
    $c = $req.control
    $protected = '(?i)(sistema|reloj|zona horaria|time\s*zone|system clock|date and time|fecha y hora|configuraci[oó]n|settings|reserv|booking|cita|appointment|agenda|vencimiento|deadline|factura|invoice|transferencia|transfer|payment|contrase|login|acept|consent|acuerdo|t[eé]rmin|privacidad|confirm|submit|enviar|compra|pago|pedido|carrito|checkout|banco|password|clave|token|secret|tarjeta|correo|email|elimina|borrar|autoriza|permitir)'
    $label = ([string]$c.label).Trim()
    $role = [string]$c.role
    $wanted = [string]$c.value
    if ($c.action -notin @('inspect','commit','verify') -or -not (Test-NovaTemporalLiteral $role $wanted) -or
        [string]::IsNullOrWhiteSpace($label) -or $label -match $protected) {
        return @{ok=$false;reason='protected_or_invalid_temporal'}
    }
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]$req.hwnd))
    if ($null -eq $root -or -not (Test-NovaActiveRoot $root) -or $root.Current.Name -match $protected) {
        return @{ok=$false;reason='window_not_active_or_protected'}
    }
    $ct = [System.Windows.Automation.ControlType]
    $cond = [System.Windows.Automation.AndCondition]::new(
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty,$ct::Spinner),
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty,$label,[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
    )
    $all = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$cond)
    if ($all.Count -ne 1) { return @{ok=$false;reason='missing_or_ambiguous_temporal'} }
    $el = $all.Item(0)
    $cur = $el.Current
    $class = if ($role -eq 'DateField') {'QDateEdit'} else {'QTimeEdit'}
    if ($cur.FrameworkId -cne 'Qt' -or $cur.ClassName -cne $class -or -not $cur.IsEnabled -or $cur.IsOffscreen -or $cur.IsPassword -or
        -not $cur.IsKeyboardFocusable -or $cur.BoundingRectangle.Width -lt 6 -or $cur.BoundingRectangle.Height -lt 6 -or
        (($cur.Name+' '+$cur.HelpText+' '+$cur.AutomationId) -match $protected)) {
        return @{ok=$false;reason='unsupported_or_protected_temporal'}
    }
    $vp=$null; $tp=$null
    if (-not $el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern,[ref]$vp) -or $vp.Current.IsReadOnly -or
        -not $el.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern,[ref]$tp)) {
        return @{ok=$false;reason='missing_temporal_patterns'}
    }
    $id = ($el.GetRuntimeId() -join ':')
    $value = [string]$vp.Current.Value
    if (-not $id -or -not (Test-NovaTemporalLiteral $role $value) -or $tp.DocumentRange.GetText(-1) -cne $value) {
        return @{ok=$false;reason='unsupported_temporal_format'}
    }
    $state = if ($value -ceq $wanted) {'equal'} else {'other'}
    if ($c.action -eq 'inspect') { return @{ok=$true;identity=$id;state=$state;current=$value} }
    if ($id -cne [string]$c.identity) { return @{ok=$false;reason='control_changed'} }
    if ($value -cne [string]$c.expected) {return @{ok=$false;reason='value_changed'}}
    if ($c.action -eq 'verify') {
        return @{ok=$true;state=$state;current=$value;focused=($el.Current.HasKeyboardFocus -and [System.Windows.Automation.Automation]::Compare($el,[System.Windows.Automation.AutomationElement]::FocusedElement))}
    }
    $offset = -1; $size = 0
    if ($role -eq 'DateField') {
        switch ([string]$c.section) {
            'day' {$offset=0;$size=2}
            'month' {$offset=3;$size=2}
            'year' {$offset=6;$size=4}
        }
    } else {
        switch ([string]$c.section) {
            'hour' {$offset=0;$size=2}
            'minute' {$offset=3;$size=2}
        }
    }
    if ($offset -lt 0) { return @{ok=$false;reason='invalid_section'} }
    if (-not (Test-NovaActiveRoot $root)) { return @{ok=$false;reason='window_not_active'} }
    $ErrorActionPreference = 'Stop'
    $el.SetFocus()
    if (-not (Test-NovaActiveRoot $root) -or -not $el.Current.HasKeyboardFocus -or
        -not [System.Windows.Automation.Automation]::Compare($el,[System.Windows.Automation.AutomationElement]::FocusedElement) -or
        $vp.Current.Value -cne $value) { return @{ok=$false;reason='focus_or_value_changed'} }
    $range=$tp.DocumentRange
    $start=[System.Windows.Automation.Text.TextPatternRangeEndpoint]::Start
    $end=[System.Windows.Automation.Text.TextPatternRangeEndpoint]::End
    $char=[System.Windows.Automation.Text.TextUnit]::Character
    $length=$value.Length
    $move = $offset+$size-$length
    if ($range.MoveEndpointByUnit($end,$char,$move) -ne $move -or $range.MoveEndpointByUnit($start,$char,$offset) -ne $offset -or
        $range.GetText(-1) -cne $value.Substring($offset,$size)) {
        return @{ok=$false;reason='section_range_unverified'}
    }
    $range.Select()
    $sel=$tp.GetSelection()
    if ($sel.Count -ne 1 -or $range.CompareEndpoints($start,$sel[0],$start) -ne 0 -or
        $range.CompareEndpoints($end,$sel[0],$end) -ne 0 -or $sel[0].GetText(-1) -cne $value.Substring($offset,$size) -or
        -not (Test-NovaActiveRoot $root) -or -not $el.Current.HasKeyboardFocus -or
        -not [System.Windows.Automation.Automation]::Compare($el,[System.Windows.Automation.AutomationElement]::FocusedElement) -or
        $vp.Current.Value -cne $value) {
        return @{ok=$false;reason='selection_or_focus_unverified'}
    }
    return @{ok=$true;selected=$true}
}


function Initialize-NovaNativeWindowHelper {
    if (-not ('NovaUiaMenuWindows' -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
public static class NovaUiaMenuWindows {
    public delegate bool EnumProc(IntPtr hwnd, IntPtr lParam);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll")] public static extern bool EnumThreadWindows(uint id, EnumProc callback, IntPtr param);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern IntPtr GetWindow(IntPtr hwnd, uint cmd);
    public static IntPtr[] VisibleThreadWindows(IntPtr root) {
        uint process; uint thread = GetWindowThreadProcessId(root, out process);
        var result = new List<IntPtr>();
        if (thread == 0 || GetForegroundWindow() != root) return result.ToArray();
        EnumThreadWindows(thread, (h, p) => {
            uint other;
            if (h != root && IsWindowVisible(h) && GetWindowThreadProcessId(h, out other) == thread && other == process) result.Add(h);
            return result.Count < 32;
        }, IntPtr.Zero);
        return result.ToArray();
    }
}
'@
    }
    }
function Get-NovaLocalQtMenus($hwnd) {
    # Only visible windows from the exact GUI thread of the active root; no desktop traversal.
    Initialize-NovaNativeWindowHelper
    if ([NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd) { return @() }
    $handles=[NovaUiaMenuWindows]::VisibleThreadWindows($hwnd)
    if ($handles.Count -ge 32) { throw 'too_many_thread_windows' }
    $result=@()
    foreach ($h in $handles) {
        $el=[System.Windows.Automation.AutomationElement]::FromHandle($h)
        if ($null -eq $el) {continue}
        $cur=$el.Current
        if ($cur.FrameworkId -ceq 'Qt' -and $cur.ClassName -ceq 'QMenu' -and -not $cur.IsOffscreen) {
            $owner=[NovaUiaMenuWindows]::GetWindow($h,4)
            if ($owner -ne [IntPtr]::Zero -and $owner -ne $hwnd) {throw 'different_popup_owner'}
            $result += $el
        }
    }
    return $result
}
function Get-NovaButtonStatus($req) {
    $c = $req.control
    $label = ([string]$c.label).Trim()
    $before = ([string]$c.expected).Trim()
    $after = ([string]$c.value).Trim()
    $menu = $c.role -eq 'MenuStatus'
    $itemName = if ($menu) {([string]$c.column).Trim()} else {$label}
    $deny = '(?i)(guardar|save|export|import|imprim|print|descarg|download|archivo|file|banco|bank|pagar|payment|login|contrase|sistema|settings|configuraci[oó]n|elimina|delete|compart|share|submit|enviar|confirm|acept|autoriza|permitir|compra|pago|pedido|carrito|checkout|privacidad|t[eé]rmin|password|clave|token|secret|tarjeta|correo|email|borrar|public)'
    if ($c.action -notin @('inspect','commit','verify','check') -or ($c.action -eq 'check' -and -not $menu) -or $itemName -notmatch '(?i)^(Mostrar|Ver|Vista previa|Visualizar)\b' -or
        ($menu -and $label -notin @('Herramientas','Vista','Opciones de vista')) -or
        -not $before -or -not $after -or $before -ieq $after -or ($label+' '+$itemName+' '+$before+' '+$after) -match $deny) {
        return @{ok=$false;reason='protected_or_invalid_button'}
    }
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]$req.hwnd))
    if ($null -eq $root -or -not (Test-NovaActiveRoot $root) -or $root.Current.Name -match $deny) {
        return @{ok=$false;reason='window_not_active_or_protected'}
    }
    $ct = [System.Windows.Automation.ControlType]
    function Find-Exact($type,[string]$name) {
        $cond=[System.Windows.Automation.AndCondition]::new(
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty,$type),
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty,$name,[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
        )
        return ,$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$cond)
    }
    $oldText=Find-Exact $ct::Text $before
    $newText=Find-Exact $ct::Text $after
    if ($menu -and $c.action -ne 'check' -and @(Get-NovaLocalQtMenus ([IntPtr]::new([int64]$req.hwnd))).Count -ne 0) {
        return @{ok=$false;reason='menu_already_open_or_not_closed'}
    }
    if ($c.action -eq 'verify') {
        if ($newText.Count -ne 1 -or $oldText.Count -ne 0) { return @{ok=$false;reason='transition_unverified'} }
        $target=$newText.Item(0)
        if ($target.Current.Name -cne $after -or $target.Current.IsOffscreen -or
            ($target.GetRuntimeId() -join ':') -cne [string]$c.revision) {
            return @{ok=$false;reason='status_identity_changed'}
        }
        return @{ok=$true;state='equal'}
    }
    if ($oldText.Count -ne 1 -or $newText.Count -ne 0) { return @{ok=$false;reason='initial_status_missing_or_ambiguous'} }
    $status=$oldText.Item(0)
    if ($status.Current.Name -cne $before -or $status.Current.IsOffscreen -or $status.Current.FrameworkId -cne 'Qt' -or $status.Current.ClassName -cne 'QLabel') {
        return @{ok=$false;reason='unsupported_status'}
    }
    $buttons=Find-Exact $ct::Button $label
    if ($buttons.Count -ne 1) { return @{ok=$false;reason='missing_or_ambiguous_button'} }
    $button=$buttons.Item(0)
    $cur=$button.Current
    if ($cur.Name -cne $label -or $cur.FrameworkId -cne 'Qt' -or $cur.ClassName -cne 'QPushButton' -or
        -not $cur.IsEnabled -or $cur.IsOffscreen -or $cur.IsPassword -or $cur.BoundingRectangle.Width -lt 6 -or $cur.BoundingRectangle.Height -lt 6 -or
        ($cur.Name+' '+$cur.HelpText+' '+$cur.AutomationId) -match $deny) {
        return @{ok=$false;reason='unsupported_or_protected_button'}
    }
    $invoke=$null
    if (-not $button.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$invoke)) {
        return @{ok=$false;reason='missing_invoke_pattern'}
    }
    $id=($button.GetRuntimeId()-join ':')
    $revision=($status.GetRuntimeId()-join ':')
    if (-not $id -or -not $revision) { return @{ok=$false;reason='missing_identity'} }
    if ($c.action -eq 'inspect') { return @{ok=$true;state='other';identity=$id;revision=$revision} }
    if ($id -cne [string]$c.identity -or $revision -cne [string]$c.revision -or -not (Test-NovaActiveRoot $root)) {
        return @{ok=$false;reason='button_or_status_changed'}
    }
    $ErrorActionPreference='Stop'
    if ($c.action -ne 'check') { $invoke.Invoke() }
    if (-not $menu) {return @{ok=$true;attempted=$true}}
    $hwnd=[IntPtr]::new([int64]$req.hwnd)
    $popups=@()
    if ($c.action -eq 'check') {
        $popups=@(Get-NovaLocalQtMenus $hwnd)
    } else {
        for ($i=0;$i -lt 4;$i++) {
            Start-Sleep -Milliseconds 65
            if ([NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd) {return @{ok=$false;reason='window_not_active'}}
            $popups=@(Get-NovaLocalQtMenus $hwnd)
            if ($popups.Count -gt 0) {break}
        }
    }
    if ($popups.Count -ne 1) {return @{ok=$false;reason='missing_or_ambiguous_popup'}}
    $popup=$popups[0]
    $popupId=($popup.GetRuntimeId()-join ':')
    if (-not $popupId -or ($c.action -eq 'check' -and $popupId -cne [string]$c.popup_identity)) {
        return @{ok=$false;reason='popup_changed'}
    }
    $pr=$popup.Current.BoundingRectangle
    $br=$button.Current.BoundingRectangle
    # Qt popup has no Win32 owner; require one newly visible QMenu in same thread AND adjacent to opening control.
    if ($pr.Width -lt 6 -or $pr.Height -lt 6 -or $pr.Right -lt $br.Left -or $pr.Left -gt $br.Right -or
        [Math]::Min([Math]::Abs($pr.Top-$br.Bottom),[Math]::Abs($pr.Bottom-$br.Top)) -gt 55) {
        return @{ok=$false;reason='popup_not_adjacent'}
    }
    $condition=[System.Windows.Automation.AndCondition]::new(
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty,$ct::MenuItem),
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty,$itemName,[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
    )
    $options=$popup.FindAll([System.Windows.Automation.TreeScope]::Descendants,$condition)
    if ($options.Count -ne 1) {return @{ok=$false;reason='missing_or_ambiguous_menu_item'}}
    $option=$options.Item(0);$oc=$option.Current;$r=$oc.BoundingRectangle
    $optionId=($option.GetRuntimeId()-join ':')
    if (-not $optionId -or ($c.action -eq 'check' -and $optionId -cne [string]$c.option_identity)) {
        return @{ok=$false;reason='menu_item_changed'}
    }
    if ($oc.Name -cne $itemName -or $oc.ClassName -cne 'QAction' -or $oc.FrameworkId -cne 'Qt' -or -not $oc.IsEnabled -or $oc.IsOffscreen -or
        ($oc.Name+' '+$oc.HelpText+' '+$oc.AutomationId) -match $deny -or $r.Width -lt 6 -or $r.Height -lt 6) {
        return @{ok=$false;reason='unsupported_or_protected_menu_item'}
    }
    $point=[System.Windows.Point]::new($r.Left+$r.Width/2.0,$r.Top+$r.Height/2.0)
    $hit=[System.Windows.Automation.AutomationElement]::FromPoint($point)
    $walker=[System.Windows.Automation.TreeWalker]::RawViewWalker
    $hitOk=$false
    for($i=0;$i -lt 10 -and $null -ne $hit;$i++){
        if([System.Windows.Automation.Automation]::Compare($hit,$option)) {$hitOk=$true;break}
        $hit=$walker.GetParent($hit)
    }
    $x=(($point.X-[double]$req.offset_x)/[double]$req.width)*1000.0
    $y=(($point.Y-[double]$req.offset_y)/[double]$req.height)*1000.0
    if (-not $hitOk -or [double]::IsNaN($x) -or [double]::IsNaN($y) -or $x -le 0 -or $x -ge 1000 -or $y -le 0 -or $y -ge 1000 -or
        [NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd -or $status.Current.Name -cne $before) {return @{ok=$false;reason='menu_item_unverified'}}
    return @{ok=$true;needs_click=$true;x_norm=$x;y_norm=$y;popup_identity=$popupId;option_identity=$optionId}
}

function Get-NovaApprovedAction($req) {
    $c=$req.control
    $title=[string]$c.window_title;$label=[string]$c.label;$before=[string]$c.expected;$after=[string]$c.value
    $shortcut=$c.role -eq 'ApprovedShortcut'
    $deny='(?i)(acept|consent|acuerdo|t[eé]rmin|privacidad|submit|enviar|env[ií]a|share|compart|public|compra|pago|pedido|carrito|checkout|banco|bank|password|contrase|clave|token|secret|tarjeta|correo|email|elimina|delete|borrar|autoriza|permitir|login|sistema|settings|configuraci[oó]n|export|descarg|imprim|print|overwrite|sobrescri|navegador|browser|whatsapp|chrome|edge|firefox)'
    if ($c.action -notin @('inspect','commit','verify') -or
        ($shortcut -and $label -cne 'Ctrl+S') -or (-not $shortcut -and $label -cnotin @('Confirmar','Validar formulario')) -or
        -not $before -or -not $after -or $before -ieq $after -or
        $title -notmatch '(?i)\b(muestra|borrador|documento|notas|editor|prueba|QA)\b' -or
        ($title+' '+$before+' '+$after) -match $deny) {return @{ok=$false;reason='invalid_or_protected_approved_action'}}
    $hwnd=[IntPtr]::new([int64]$req.hwnd)
    $root=[System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
    if ($null -eq $root -or $root.Current.Name -cne $title -or $root.Current.FrameworkId -cne 'Qt' -or
        $root.Current.ClassName -cnotin @('QMainWindow','QWidget','QDialog') -or -not (Test-NovaActiveRoot $root)) {
        return @{ok=$false;reason='named_window_not_active'}
    }
    # The native thread helper also guarantees the exact native foreground HWND. No active QMenu.
    $menus=@(Get-NovaLocalQtMenus $hwnd)
    if ([NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd -or $menus.Count -ne 0) {return @{ok=$false;reason='wrong_foreground_or_popup'}}
    $ct=[System.Windows.Automation.ControlType]
    function Find-ApprovedExact($type,[string]$name) {
        $cond=[System.Windows.Automation.AndCondition]::new(
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty,$type),
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty,$name,[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
        )
        return ,$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$cond)
    }
    $old=Find-ApprovedExact $ct::Text $before
    $new=Find-ApprovedExact $ct::Text $after
    if ($c.action -eq 'verify') {
        if ($old.Count -ne 0 -or $new.Count -ne 1) {return @{ok=$false;reason='transition_unverified'}}
        $el=$new.Item(0)
        if ($el.Current.Name -cne $after -or $el.Current.IsOffscreen -or ($el.GetRuntimeId()-join ':') -cne [string]$c.revision) {
            return @{ok=$false;reason='status_identity_changed'}
        }
        return @{ok=$true;state='equal'}
    }
    if ($old.Count -ne 1 -or $new.Count -ne 0) {return @{ok=$false;reason='initial_status_missing_or_ambiguous'}}
    $status=$old.Item(0);$sc=$status.Current
    if ($sc.FrameworkId -cne 'Qt' -or $sc.ClassName -cne 'QLabel' -or $sc.Name -cne $before -or $sc.IsOffscreen) {
        return @{ok=$false;reason='unsupported_status'}
    }
    $revision=($status.GetRuntimeId()-join ':')
    $target=$root;$invoke=$null
    if (-not $shortcut) {
        $buttons=Find-ApprovedExact $ct::Button $label
        if ($buttons.Count -ne 1) {return @{ok=$false;reason='missing_or_ambiguous_button'}}
        $target=$buttons.Item(0);$tc=$target.Current
        if ($tc.Name -cne $label -or $tc.ClassName -cne 'QPushButton' -or $tc.FrameworkId -cne 'Qt' -or -not $tc.IsEnabled -or $tc.IsOffscreen -or
            $tc.IsPassword -or ($tc.Name+' '+$tc.HelpText+' '+$tc.AutomationId) -match $deny -or
            -not $target.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$invoke)) {
            return @{ok=$false;reason='unsupported_or_protected_button'}
        }
    }
    $id=($target.GetRuntimeId()-join ':')
    if (-not $id -or -not $revision) {return @{ok=$false;reason='missing_identity'}}
    if ($c.action -eq 'inspect') {return @{ok=$true;state='other';identity=$id;revision=$revision}}
    if ($id -cne [string]$c.identity -or $revision -cne [string]$c.revision -or
        [NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd -or -not (Test-NovaActiveRoot $root)) {
        return @{ok=$false;reason='target_or_window_changed'}
    }
    if ($shortcut) {return @{ok=$true;needs_shortcut=$true}}
    if (@($c.form_guards).Count -gt 0) {
        $guards=@($c.form_guards)
        if ($label -cne 'Validar formulario' -or $guards.Count -ne 3 -or @($guards | ForEach-Object {$_.role} | Sort-Object -Unique).Count -ne 3) {
            return @{ok=$false;reason='invalid_form_guard'}
        }
        foreach ($g in $guards) {
            if (-not $g.identity -or -not $g.label -or $g.role -notin @('Edit','ComboBox','CheckBox')) {return @{ok=$false;reason='invalid_form_guard'}}
            if ($g.role -eq 'Edit') {
                $result=Get-NovaEdit @{hwnd=$req.hwnd;edit=@{action='verify';label=$g.label;value=$g.value;identity=$g.identity;replace=$false;multiline=$false}}
            } else {
                $result=Get-NovaControl @{hwnd=$req.hwnd;control=@{action='verify';role=$g.role;label=$g.label;value=$g.value;identity=$g.identity}}
            }
            if ($result.ok -ne $true -or $result.state -cne 'equal') {return @{ok=$false;reason='form_guard_failed'}}
        }
        if ([NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd -or -not (Test-NovaActiveRoot $root) -or
            $status.Current.Name -cne $before -or $status.Current.IsOffscreen -or -not $target.Current.IsEnabled) {
            return @{ok=$false;reason='form_target_changed'}
        }
    }
    $ErrorActionPreference='Stop'
    $invoke.Invoke()
    return @{ok=$true;attempted=$true}
}

function Get-NovaDialogFlow($req) {
    $c=$req.control
    $title=[string]$c.window_title;$dialogTitle=[string]$c.dialog_title
    $before=[string]$c.expected;$after=[string]$c.value
    $field=[string]$c.field_label;$literal=[string]$c.field_value
    $deny='(?i)(consent|acuerdo|t[eé]rmin|privacidad|submit|enviar|env[ií]a|share|compart|public|compra|pago|pedido|carrito|checkout|banco|bank|password|contrase|clave|token|secret|tarjeta|correo|email|elimina|delete|borrar|autoriza|permitir|login|sistema|settings|configuraci[oó]n|export|descarg|imprim|print|overwrite|sobrescri|navegador|browser|whatsapp|chrome|edge|firefox)'
    if ($c.action -notin @('inspect','commit','accept','verify') -or [string]$c.label -cne 'Abrir diálogo' -or
        -not $field -or -not $literal -or -not $before -or -not $after -or $before -ieq $after -or $title -ieq $dialogTitle -or
        $title -notmatch '(?i)\b(muestra|borrador|documento|notas|editor|prueba|QA)\b' -or
        $dialogTitle -notmatch '(?i)\b(muestra|borrador|documento|notas|editor|prueba|QA)\b' -or
        ($title+' '+$dialogTitle+' '+$field+' '+$literal+' '+$before+' '+$after) -match $deny) {
        return @{ok=$false;reason='invalid_or_protected_dialog'}
    }
    $hwnd=[IntPtr]::new([int64]$req.hwnd)
    $root=[System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
    if ($null -eq $root -or $root.Current.Name -cne $title -or $root.Current.FrameworkId -cne 'Qt' -or $root.Current.ClassName -cnotin @('QMainWindow','QWidget')) {
        return @{ok=$false;reason='invalid_parent_window'}
    }
    # Initializes the fixed native helper on parent inspect/commit. Accept/verify require that same runtime.
    if ($c.action -in @('inspect','commit')) {
        if (-not (Test-NovaActiveRoot $root)) {return @{ok=$false;reason='parent_not_active'}}
        Initialize-NovaNativeWindowHelper
        if ([NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd) {return @{ok=$false;reason='parent_popup_or_focus'}}
        $threadWindows=[NovaUiaMenuWindows]::VisibleThreadWindows($hwnd)
        if ($threadWindows.Count -ge 32) {return @{ok=$false;reason='too_many_thread_windows'}}
        foreach($h in $threadWindows) {
            $other=[System.Windows.Automation.AutomationElement]::FromHandle($h)
            if ($other -and $other.Current.FrameworkId -ceq 'Qt') {
                if ($other.Current.ClassName -ceq 'QMenu') {return @{ok=$false;reason='parent_popup_or_focus'}}
                if ($other.Current.ClassName -ceq 'QDialog') {return @{ok=$false;reason='dialog_already_open'}}
            }
        }
    } elseif (-not ('NovaUiaMenuWindows' -as [type])) {return @{ok=$false;reason='missing_dialog_context'}}
    $ct=[System.Windows.Automation.ControlType]
    function Find-DialogExact($from,$type,[string]$name) {
        $cond=[System.Windows.Automation.AndCondition]::new(
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty,$type),
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty,$name,[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
        )
        return ,$from.FindAll([System.Windows.Automation.TreeScope]::Descendants,$cond)
    }
    function Bound-Dialog([IntPtr]$child) {
        if ($child -eq [IntPtr]::Zero -or $child -eq $hwnd -or [NovaUiaMenuWindows]::GetForegroundWindow() -ne $child -or
            [NovaUiaMenuWindows]::GetWindow($child,4) -ne $hwnd -or -not [NovaUiaMenuWindows]::IsWindowVisible($child)) {return $null}
        [uint32]$rootPid=0;[uint32]$childPid=0
        $rootTid=[NovaUiaMenuWindows]::GetWindowThreadProcessId($hwnd,[ref]$rootPid)
        $childTid=[NovaUiaMenuWindows]::GetWindowThreadProcessId($child,[ref]$childPid)
        if ($rootTid -eq 0 -or $rootTid -ne $childTid -or $rootPid -ne $childPid) {return $null}
        $el=[System.Windows.Automation.AutomationElement]::FromHandle($child)
        if ($null -eq $el -or $el.Current.ClassName -cne 'QDialog' -or $el.Current.FrameworkId -cne 'Qt' -or
            $el.Current.Name -cne $dialogTitle -or -not (Test-NovaActiveRoot $el)) {return $null}
        return $el
    }
    # One filtered subtree search for the exact parent state/control candidates
    # rather than traversing the same provider tree three times.
    $tp=[System.Windows.Automation.AutomationElement]::ControlTypeProperty
    $np=[System.Windows.Automation.AutomationElement]::NameProperty
    $flags=[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase
    $conds=@(
        [System.Windows.Automation.AndCondition]::new([System.Windows.Automation.PropertyCondition]::new($tp,$ct::Text),[System.Windows.Automation.PropertyCondition]::new($np,$before,$flags)),
        [System.Windows.Automation.AndCondition]::new([System.Windows.Automation.PropertyCondition]::new($tp,$ct::Text),[System.Windows.Automation.PropertyCondition]::new($np,$after,$flags))
    )
    if ($c.action -ne 'verify') {$conds += [System.Windows.Automation.AndCondition]::new([System.Windows.Automation.PropertyCondition]::new($tp,$ct::Button),[System.Windows.Automation.PropertyCondition]::new($np,'Abrir diálogo',$flags))}
    $matches=$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,[System.Windows.Automation.OrCondition]::new([System.Windows.Automation.Condition[]]$conds))
    $old=@();$new=@();$buttons=@()
    foreach($el in $matches){
        $cur=$el.Current
        if ($cur.ControlType -eq $ct::Text) {
            if ($cur.Name -ieq $before) {$old += $el}
            elseif ($cur.Name -ieq $after) {$new += $el}
        } elseif ($cur.ControlType -eq $ct::Button -and $cur.Name -ieq 'Abrir diálogo') {$buttons += $el}
    }
    if ($c.action -eq 'verify') {
        $child=[IntPtr]::new([int64]$c.dialog_hwnd)
        if ($child -eq [IntPtr]::Zero -or [NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd -or
            [NovaUiaMenuWindows]::IsWindowVisible($child) -or -not (Test-NovaActiveRoot $root) -or
            $old.Count -ne 0 -or $new.Count -ne 1 -or ($new[0].GetRuntimeId()-join ':') -cne [string]$c.revision -or
            $new[0].Current.IsOffscreen -or $new[0].Current.Name -cne $after) {
            return @{ok=$false;reason='dialog_close_or_status_unverified'}
        }
        return @{ok=$true;state='equal'}
    }
    if ($old.Count -ne 1 -or $new.Count -ne 0) {return @{ok=$false;reason='parent_status_changed_or_ambiguous'}}
    $status=$old[0]
    if ($status.Current.Name -cne $before -or $status.Current.ClassName -cne 'QLabel' -or $status.Current.FrameworkId -cne 'Qt') {
        return @{ok=$false;reason='unsupported_parent_status'}
    }
    $revision=($status.GetRuntimeId()-join ':')
    if ($buttons.Count -ne 1) {return @{ok=$false;reason='missing_or_ambiguous_opener'}}
    $button=$buttons[0];$bc=$button.Current
    if ($bc.Name -cne 'Abrir diálogo' -or $bc.ClassName -cne 'QPushButton' -or $bc.FrameworkId -cne 'Qt' -or
        ($bc.Name+' '+$bc.HelpText+' '+$bc.AutomationId) -match $deny) {return @{ok=$false;reason='unsupported_opener'}}
    $id=($button.GetRuntimeId()-join ':')
    if (-not $id -or -not $revision) {return @{ok=$false;reason='missing_parent_identity'}}
    if ($c.action -eq 'inspect') {
        if (-not $bc.IsEnabled -or $bc.IsOffscreen -or $status.Current.IsOffscreen){return @{ok=$false;reason='opener_not_visible'}}
        return @{ok=$true;state='other';identity=$id;revision=$revision}
    }
    if ($id -cne [string]$c.identity -or $revision -cne [string]$c.revision) {return @{ok=$false;reason='parent_identity_changed'}}
    if ($c.action -eq 'commit') {
        $invoke=$null
        if (-not $bc.IsEnabled -or $bc.IsOffscreen -or -not $button.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$invoke) -or
            [NovaUiaMenuWindows]::GetForegroundWindow() -ne $hwnd -or -not (Test-NovaActiveRoot $root)){
            return @{ok=$false;reason='opener_not_ready'}
        }
        $ErrorActionPreference='Stop'
        $invoke.Invoke()
        for($i=0;$i -lt 12;$i++){
            Start-Sleep -Milliseconds 60
            $child=[NovaUiaMenuWindows]::GetForegroundWindow()
            if ($child -eq $hwnd) {continue}
            $dlg=Bound-Dialog $child
            if ($null -eq $dlg) {return @{ok=$false;reason='unexpected_dialog_or_focus'}}
            $dialogId=($dlg.GetRuntimeId()-join ':')
            if (-not $dialogId) {return @{ok=$false;reason='missing_dialog_identity'}}
            return @{ok=$true;dialog_hwnd=$child.ToInt64();dialog_identity=$dialogId}
        }
        return @{ok=$false;reason='dialog_not_opened'}
    }
    $child=[IntPtr]::new([int64]$c.dialog_hwnd)
    $dlg=Bound-Dialog $child
    if ($null -eq $dlg -or ($dlg.GetRuntimeId()-join ':') -cne [string]$c.dialog_identity) {return @{ok=$false;reason='dialog_identity_changed'}}
    if (-not $c.field_identity) {return @{ok=$false;reason='missing_dialog_field_identity'}}
    $accepted=Find-DialogExact $dlg $ct::Button 'Aceptar'
    if ($accepted.Count -ne 1) {return @{ok=$false;reason='missing_or_ambiguous_accept'}}
    $accept=$accepted.Item(0);$ac=$accept.Current;$ap=$null
    if ($ac.Name -cne 'Aceptar' -or $ac.ClassName -cne 'QPushButton' -or $ac.FrameworkId -cne 'Qt' -or -not $ac.IsEnabled -or $ac.IsOffscreen -or
        ($ac.HelpText+' '+$ac.AutomationId) -match $deny -or -not $accept.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$ap)) {
        return @{ok=$false;reason='unsupported_accept'}
    }
    $checked=Get-NovaEdit @{hwnd=$child.ToInt64();edit=@{action='verify';label=$field;value=$literal;identity=$c.field_identity;replace=$false;multiline=$false}}
    if ($checked.ok -ne $true -or $checked.state -cne 'equal' -or $null -eq (Bound-Dialog $child) -or $status.Current.Name -cne $before) {
        return @{ok=$false;reason='dialog_field_or_status_changed'}
    }
    $ErrorActionPreference='Stop'
    $ap.Invoke()
    return @{ok=$true;attempted=$true}
}

function Get-NovaListReorder($req) {
    $c=$req.control
    $title=[string]$c.window_title;$label=[string]$c.label;$source=[string]$c.value
    $deny='(?i)(acept|consent|acuerdo|t[eé]rmin|privacidad|confirm|submit|enviar|env[ií]a|share|compart|public|compra|pago|pedido|carrito|checkout|banco|bank|password|contrase|clave|token|secret|tarjeta|correo|email|elimina|delete|borrar|autoriza|permitir|login|sistema|settings|configuraci[oó]n|export|descarg|imprim|print|navegador|browser|whatsapp|chrome|edge|firefox)'
    if ($c.action -notin @('inspect','commit','verify') -or -not $label -or -not $source -or $title -notmatch '(?i)\b(muestra|borrador|documento|notas|editor|prueba|QA)\b' -or
        ($title+' '+$label+' '+$source) -match $deny) {return @{ok=$false;reason='protected_or_invalid_reorder'}}
    $hwnd=[IntPtr]::new([int64]$req.hwnd)
    $root=[System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
    if ($null -eq $root -or $root.Current.Name -cne $title -or $root.Current.FrameworkId -cne 'Qt' -or -not (Test-NovaActiveRoot $root)) {
        return @{ok=$false;reason='named_window_not_active'}
    }
    $ct=[System.Windows.Automation.ControlType]
    $cond=[System.Windows.Automation.AndCondition]::new(
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty,$ct::List),
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty,$label,[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
    )
    $lists=$root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$cond)
    if ($lists.Count -ne 1) {return @{ok=$false;reason='missing_or_ambiguous_list'}}
    $list=$lists.Item(0);$lc=$list.Current;$bounds=$lc.BoundingRectangle
    if ($lc.Name -cne $label -or $lc.FrameworkId -cne 'Qt' -or $lc.ClassName -cne 'QListWidget' -or -not $lc.IsEnabled -or $lc.IsOffscreen -or
        ($lc.Name+' '+$lc.HelpText+' '+$lc.AutomationId) -match $deny -or $bounds.Width -lt 16 -or $bounds.Height -lt 16) {
        return @{ok=$false;reason='unsupported_or_protected_list'}
    }
    $children=$list.FindAll([System.Windows.Automation.TreeScope]::Children,[System.Windows.Automation.Condition]::TrueCondition)
    if ($children.Count -lt 2 -or $children.Count -gt 20) {return @{ok=$false;reason='unsupported_list_size'}}
    $items=@();$names=@()
    $previousBottom=[double]::NegativeInfinity
    foreach($el in $children){
        $cur=$el.Current;$r=$cur.BoundingRectangle;$name=[string]$cur.Name
        if ($cur.ControlType -ne $ct::ListItem -or $cur.FrameworkId -cne 'Qt' -or -not $cur.IsEnabled -or $cur.IsOffscreen -or -not $name.Trim() -or $name.Length -gt 40 -or
            ($name+' '+$cur.HelpText+' '+$cur.AutomationId) -match $deny -or $r.Width -lt 10 -or $r.Height -lt 10 -or
            $r.Left -lt $bounds.Left -or $r.Right -gt $bounds.Right -or $r.Top -lt $bounds.Top -or $r.Bottom -gt $bounds.Bottom -or $r.Top -lt ($previousBottom-1)) {
            return @{ok=$false;reason='unsupported_or_hidden_list_item'}
        }
        if ($names -icontains $name) {return @{ok=$false;reason='duplicate_list_item'}}
        $names += $name;$items += @{el=$el;rect=$r};$previousBottom=$r.Bottom
    }
    if (-not ($names -ccontains $source)) {return @{ok=$false;reason='missing_source_item'}}
    $sourceIndex=[Array]::IndexOf([string[]]$names,$source)
    if ($sourceIndex -lt 0) {return @{ok=$false;reason='missing_source_item'}}
    $desired=@($source)+@($names|Where-Object {$_ -cne $source})
    function Order-Hash($values) {
        $data=ConvertTo-Json -InputObject @($values) -Compress
        $sha=[Security.Cryptography.SHA256]::Create()
        try {return (-join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($data)) | ForEach-Object {$_.ToString('x2')}))} finally {$sha.Dispose()}
    }
    $id=($list.GetRuntimeId()-join ':')
    $rev=Order-Hash $names
    $expected=Order-Hash $desired
    if (-not $id) {return @{ok=$false;reason='missing_list_identity'}}
    $state=if($rev -ceq $expected){'equal'}else{'other'}
    if ($c.action -eq 'inspect') {return @{ok=$true;state=$state;identity=$id;revision=$rev;expected_order=$expected}}
    if ($id -cne [string]$c.identity) {return @{ok=$false;reason='list_identity_changed'}}
    if ($c.action -eq 'verify') {
        if ($rev -cne [string]$c.expected_order) {return @{ok=$false;reason='order_unverified'}}
        return @{ok=$true;state='equal'}
    }
    if ($rev -cne [string]$c.revision -or $expected -cne [string]$c.expected_order) {return @{ok=$false;reason='list_order_changed'}}
    if ($sourceIndex -eq 0) {return @{ok=$true;state='equal'}}
    $sr=$items[$sourceIndex].rect;$dr=$items[0].rect
    $minX=[Math]::Max($sr.Left,$dr.Left)+6;$maxX=[Math]::Min($sr.Right,$dr.Right)-6
    if ($maxX -lt $minX) {return @{ok=$false;reason='no_vertical_drag_path'}}
    $x=[Math]::Round(($minX+$maxX)/2)
    $sy=[Math]::Round($sr.Top+$sr.Height/2);$dy=[Math]::Round($dr.Top+1)
    if ($sy-$dy -lt 18) {return @{ok=$false;reason='drag_distance_too_short'}}
    function Hit-Exact($point,$target) {
        $hit=[System.Windows.Automation.AutomationElement]::FromPoint($point)
        $walker=[System.Windows.Automation.TreeWalker]::RawViewWalker
        for($i=0;$i -lt 12 -and $null -ne $hit;$i++){
            if([System.Windows.Automation.Automation]::Compare($hit,$target)){return $true}
            $hit=$walker.GetParent($hit)
        }
        return $false
    }
    $sourceHit=Hit-Exact ([System.Windows.Point]::new($x,$sy)) $items[$sourceIndex].el
    # Qt can expose the first physical pixel at the row edge as the list
    # border on fractional DPI. Try only its narrow upper insertion strip,
    # requiring the exact same item and keeping the first valid point.
    $destinationHit=$false
    $maxInset=[int][Math]::Min(4,[Math]::Floor($dr.Height/5))
    for($inset=1;$inset -le $maxInset;$inset++){
        $candidate=[Math]::Round($dr.Top+$inset)
        if (Hit-Exact ([System.Windows.Point]::new($x,$candidate)) $items[0].el) {
            $dy=$candidate;$destinationHit=$true;break
        }
    }
    $rootActive=Test-NovaActiveRoot $root
    if (-not $sourceHit -or -not $destinationHit -or -not $rootActive) {
        return @{ok=$false;reason='source_or_destination_obscured';source_hit=[bool]$sourceHit;destination_hit=[bool]$destinationHit;root_active=[bool]$rootActive}
    }
    if ($sy-$dy -lt 18) {return @{ok=$false;reason='drag_distance_too_short'}}
    # Every item center on the direct vertical path must still belong to the same list.
    for($i=0;$i -le $sourceIndex;$i++){
        $r=$items[$i].rect
        if (-not (Hit-Exact ([System.Windows.Point]::new($x,$r.Top+$r.Height/2)) $items[$i].el)) {
            return @{ok=$false;reason='drag_path_obscured'}
        }
    }
    $xn=(($x-[double]$req.offset_x)/[double]$req.width)*1000.0
    $yn=(($sy-[double]$req.offset_y)/[double]$req.height)*1000.0
    $endYn=(($dy-[double]$req.offset_y)/[double]$req.height)*1000.0
    if ($xn -le 0 -or $xn -ge 1000 -or $yn -le 0 -or $yn -ge 1000 -or $endYn -le 0 -or $endYn -ge 1000) {
        return @{ok=$false;reason='drag_outside_monitor'}
    }
    return @{ok=$true;needs_drag=$true;x_norm=$xn;y_norm=$yn;end_x_norm=$xn;end_y_norm=$endYn;
             list_bounds=@([int][Math]::Ceiling($bounds.Left),[int][Math]::Ceiling($bounds.Top),[int][Math]::Floor($bounds.Right),[int][Math]::Floor($bounds.Bottom))}
}
function Get-NovaControl($req) {
    $c = $req.control
    if ($c.role -eq 'TableCell') { return Get-NovaTableCell $req }
    if ($c.role -eq 'ListReorder') { return Get-NovaListReorder $req }
    if ($c.role -eq 'DialogFlow') { return Get-NovaDialogFlow $req }
    if ($c.role -in @('ApprovedButton','ApprovedShortcut')) { return Get-NovaApprovedAction $req }
    if ($c.role -in @('ButtonStatus','MenuStatus')) { return Get-NovaButtonStatus $req }
    if ($c.role -in @('DateField','TimeField')) { return Get-NovaTemporal $req }
    if ([string]$c.action -notin @('inspect','commit','verify')) { return @{ok=$false; reason='invalid_action'} }
    $ct = [System.Windows.Automation.ControlType]
    $type = switch ([string]$c.role) {
        'CheckBox' { $ct::CheckBox }
        'Slider' { $ct::Slider }
        'Spinner' { $ct::Spinner }
        'ScrollBar' { $ct::ScrollBar }
        'ComboBox' { $ct::ComboBox }
        default { $null }
    }
    $label = ([string]$c.label).Trim()
    if ($null -eq $type -or [string]::IsNullOrWhiteSpace($label)) { return @{ok=$false; reason='invalid_role_or_label'} }
    $protected = '(?i)(acept|consent|acuerdo|t[eé]rmin|privacidad|confirm|submit|enviar|env[ií]a|share|compart|public|compra|pago|pedido|carrito|checkout|banco|password|contrase|clave|token|secret|tarjeta|correo|email|elimina|borrar|autoriza|permitir)'
    if ($label -match $protected) { return @{ok=$false; reason='protected_control'} }
    $root = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]::new([int64]$req.hwnd))
    if ($null -eq $root -or -not (Test-NovaActiveRoot $root)) { return @{ok=$false; reason='window_not_active'} }
    $cond = [System.Windows.Automation.AndCondition]::new(
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $type),
        [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, $label, [System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
    )
    $items = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    $found = @()
    foreach ($el in $items) {
        if (-not $el.Current.IsOffscreen -and $el.Current.BoundingRectangle.Width -ge 6 -and $el.Current.BoundingRectangle.Height -ge 6) { $found += $el }
        if ($found.Count -gt 1) { return @{ok=$false; reason='ambiguous_control'} }
    }
    if ($found.Count -ne 1) { return @{ok=$false; reason='missing_control'} }
    $target = $found[0]
    $cur = $target.Current
    if (-not $cur.IsEnabled -or $cur.IsPassword -or (($cur.Name + ' ' + $cur.HelpText + ' ' + $cur.AutomationId) -match $protected)) {
        return @{ok=$false; reason='protected_or_disabled_control'}
    }
    $identity = ($target.GetRuntimeId() -join ':')
    if ([string]::IsNullOrEmpty($identity)) { return @{ok=$false; reason='missing_identity'} }
    $pattern = $null
    if ($c.role -eq 'CheckBox') {
        if ([string]$c.value -notin @('On','Off')) { return @{ok=$false; reason='invalid_toggle_value'} }
        if (-not $target.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern) -or $null -eq $pattern) {
            return @{ok=$false; reason='missing_toggle_pattern'}
        }
        $revision = $pattern.Current.ToggleState.ToString()
        if ($revision -notin @('On','Off')) { return @{ok=$false; reason='indeterminate_toggle'} }
        $equal = $revision -ceq [string]$c.value
    } elseif ($c.role -eq 'ComboBox') {
        $desired = ([string]$c.value).Trim()
        if ([string]::IsNullOrWhiteSpace($desired) -or $desired.Length -gt 40 -or $desired -match $protected) {
            return @{ok=$false; reason='protected_or_invalid_option'}
        }
        $selected = $null
        $sp = $null
        if ($target.TryGetCurrentPattern([System.Windows.Automation.SelectionPattern]::Pattern,[ref]$sp) -and $null -ne $sp) {
            $currentItems = @($sp.Current.GetSelection())
            if ($currentItems.Count -eq 1) { $selected = [string]$currentItems[0].Current.Name }
        }
        if ($null -eq $selected) {
            # Some non-editable dropdown providers (Qt) report IsReadOnly=false despite exposing no Edit child.
            # Read ValuePattern only as state evidence, never write it; SelectionItemPattern.Select is the only mutation.
            $vp = $null
            $expand = $null
            $editCond = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Edit)
            $edits = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $editCond)
            if ($edits.Count -eq 0 -and $target.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern,[ref]$expand) -and
                $target.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern,[ref]$vp) -and $null -ne $vp) {
                $selected = [string]$vp.Current.Value
            }
        }
        if ($null -eq $selected) { return @{ok=$false; reason='missing_selection_state'} }
        if ($c.action -eq 'inspect' -and [bool]$c.preflight_option) {
            # Verify an option without applying it. Only this known provider, closed and noneditable.
            $ep=$null;$valuePattern=$null
            if ($cur.FrameworkId -cne 'Qt' -or $cur.ClassName -cne 'QComboBox' -or
                -not $target.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern,[ref]$ep) -or
                -not $target.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern,[ref]$valuePattern) -or
                $ep.Current.ExpandCollapseState.ToString() -ne 'Collapsed' -or $valuePattern.Current.Value -cne $selected) {
                return @{ok=$false;reason='option_preflight_unsupported'}
            }
            $optionCond=[System.Windows.Automation.AndCondition]::new(
                [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty,$ct::ListItem),
                [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty,$desired,[System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
            )
            $okOption=$false;$closed=$false
            try {
                if (-not (Test-NovaActiveRoot $root)) {return @{ok=$false;reason='window_not_active'}}
                $ep.Expand()
                for ($i=0;$i -lt 8;$i++) {
                    Start-Sleep -Milliseconds 65
                    if (-not (Test-NovaActiveRoot $root)) {break}
                    if ($ep.Current.ExpandCollapseState.ToString() -eq 'Expanded') {break}
                }
                if ($ep.Current.ExpandCollapseState.ToString() -eq 'Expanded' -and (Test-NovaActiveRoot $root)) {
                    $options=$target.FindAll([System.Windows.Automation.TreeScope]::Descendants,$optionCond)
                    if ($options.Count -eq 1) {
                        $oc=$options.Item(0).Current
                        $okOption=($oc.Name -ceq $desired -and $oc.IsEnabled -and -not $oc.IsOffscreen -and -not (($oc.Name+' '+$oc.HelpText+' '+$oc.AutomationId) -match $protected))
                    }
                }
            } finally {
                if ((Test-NovaActiveRoot $root) -and $ep.Current.ExpandCollapseState.ToString() -eq 'Expanded') {
                    $ep.Collapse()
                    for ($i=0;$i -lt 8;$i++) {
                        Start-Sleep -Milliseconds 65
                        if (-not (Test-NovaActiveRoot $root)) {break}
                        if ($ep.Current.ExpandCollapseState.ToString() -eq 'Collapsed') {break}
                    }
                }
                $closed=($ep.Current.ExpandCollapseState.ToString() -eq 'Collapsed' -and (Test-NovaActiveRoot $root) -and $valuePattern.Current.Value -ceq $selected)
            }
            if (-not $closed) {return @{ok=$false;reason='option_preflight_not_restored'}}
            if (-not $okOption) {return @{ok=$false;reason='missing_or_ambiguous_preflight_option'}}
        }
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try { $revision = -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($selected)) | ForEach-Object { $_.ToString('x2') }) } finally { $sha.Dispose() }
        $equal = $selected -ceq $desired
    } elseif ($c.role -eq 'ScrollBar') {
        if ([string]$c.value -notin @('Start','End')) { return @{ok=$false; reason='invalid_scroll_direction'} }
        if (-not $target.TryGetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern,[ref]$pattern) -or $null -eq $pattern -or $pattern.Current.IsReadOnly) {
            return @{ok=$false; reason='not_editable_range'}
        }
        $min = [double]$pattern.Current.Minimum
        $max = [double]$pattern.Current.Maximum
        $current = [double]$pattern.Current.Value
        if ([double]::IsNaN($min) -or [double]::IsNaN($max) -or [double]::IsNaN($current) -or
            [double]::IsInfinity($min) -or [double]::IsInfinity($max) -or [double]::IsInfinity($current) -or
            $max -le $min -or $current -lt $min -or $current -gt $max) {
            return @{ok=$false; reason='invalid_scroll_range'}
        }
        $desired = if ($c.value -eq 'End') { $max } else { $min }
        $culture = [Globalization.CultureInfo]::InvariantCulture
        $revision = $current.ToString('R',$culture) + ':' + $min.ToString('R',$culture) + ':' + $max.ToString('R',$culture)
        $equal = [Math]::Abs($current - $desired) -lt 0.000001
    } else {
        $desired = 0.0
        if (-not [double]::TryParse([string]$c.value, [Globalization.NumberStyles]::Integer, [Globalization.CultureInfo]::InvariantCulture, [ref]$desired)) { return @{ok=$false; reason='invalid_numeric_value'} }
        if ([Math]::Abs($desired) -gt 10000 -or -not $target.TryGetCurrentPattern([System.Windows.Automation.RangeValuePattern]::Pattern,[ref]$pattern) -or $null -eq $pattern -or $pattern.Current.IsReadOnly) {
            return @{ok=$false; reason='not_editable_range'}
        }
        if ($desired -lt $pattern.Current.Minimum -or $desired -gt $pattern.Current.Maximum) { return @{ok=$false; reason='out_of_range'} }
        $current = [double]$pattern.Current.Value
        $revision = $current.ToString('R', [Globalization.CultureInfo]::InvariantCulture)
        $equal = [Math]::Abs($current - $desired) -lt 0.000001
    }
    $state = if ($equal) {'equal'} else {'other'}
    if ($c.action -eq 'inspect') { return @{ok=$true; state=$state; identity=$identity; revision=$revision} }
    if ([string]$c.identity -cne $identity) { return @{ok=$false; reason='control_changed'} }
    if ($c.action -eq 'verify') { return @{ok=$true; state=$state} }
    if ([string]$c.revision -cne $revision) { return @{ok=$false; reason='value_changed'} }
    if (-not (Test-NovaActiveRoot $root)) { return @{ok=$false; reason='window_not_active'} }
    if (-not $equal) {
        $ErrorActionPreference = 'Stop'
        if ($c.role -eq 'CheckBox') {
            $pattern.Toggle()
        } elseif ($c.role -eq 'ComboBox') {
            $itemCond = [System.Windows.Automation.AndCondition]::new(
                [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::ListItem),
                [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, $desired, [System.Windows.Automation.PropertyConditionFlags]::IgnoreCase)
            )
            $options = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $itemCond)
            $expanded = $false
            $readyForClick = $false
            $ep = $null
            try {
                if (($options.Count -eq 0 -or ($options.Count -eq 1 -and $options.Item(0).Current.IsOffscreen)) -and
                    $target.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern,[ref]$ep) -and
                    $null -ne $ep -and $ep.Current.ExpandCollapseState.ToString() -eq 'Collapsed') {
                    if (-not (Test-NovaActiveRoot $root)) { return @{ok=$false; reason='window_not_active'} }
                    $ep.Expand()
                    $expanded = $true
                    for ($attempt=0; $attempt -lt 4; $attempt++) {
                        Start-Sleep -Milliseconds 60
                        if (-not (Test-NovaActiveRoot $root)) { break }
                        $options = $target.FindAll([System.Windows.Automation.TreeScope]::Descendants, $itemCond)
                        if ($options.Count -ne 0) { break }
                    }
                }
                if ($options.Count -ne 1) { return @{ok=$false; reason='missing_or_ambiguous_option'} }
                $option = $options.Item(0)
                if (-not $option.Current.IsEnabled -or $option.Current.IsOffscreen -or $option.Current.IsPassword -or
                    (($option.Current.Name + ' ' + $option.Current.HelpText + ' ' + $option.Current.AutomationId) -match $protected)) {
                    return @{ok=$false; reason='protected_disabled_or_hidden_option'}
                }
                $ip = $null
                if (-not $option.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern,[ref]$ip) -or $null -eq $ip) {
                    return @{ok=$false; reason='missing_selection_item_pattern'}
                }
                if (-not (Test-NovaActiveRoot $root)) { return @{ok=$false; reason='window_not_active'} }
                # Select/Invoke can highlight without accepting a Qt combo item. Supply a single exact visible option
                # for the existing protected physical input dispatcher. Never invoke an unrelated control.
                $r = $option.Current.BoundingRectangle
                if ($r.Width -lt 6 -or $r.Height -lt 6) { return @{ok=$false; reason='invalid_option_bounds'} }
                $x = ((($r.Left - [double]$req.offset_x) + $r.Width / 2.0) / [double]$req.width) * 1000.0
                $y = ((($r.Top - [double]$req.offset_y) + $r.Height / 2.0) / [double]$req.height) * 1000.0
                if ([double]::IsNaN($x) -or [double]::IsNaN($y) -or $x -le 0 -or $x -ge 1000 -or $y -le 0 -or $y -ge 1000) {
                    return @{ok=$false; reason='option_outside_monitor'}
                }
                $point = [System.Windows.Point]::new($r.Left + $r.Width/2.0, $r.Top + $r.Height/2.0)
                $hit = [System.Windows.Automation.AutomationElement]::FromPoint($point)
                $hitOK = $false
                $walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
                for ($depth=0; $depth -lt 12 -and $null -ne $hit; $depth++) {
                    if ([System.Windows.Automation.Automation]::Compare($hit, $option)) { $hitOK = $true; break }
                    $hit = $walker.GetParent($hit)
                }
                if (-not $hitOK) { return @{ok=$false; reason='option_obscured_or_unverifiable'} }
                $readyForClick = $true
                return @{ok=$true; needs_click=$true; x_norm=$x; y_norm=$y}
            } catch {
                return @{ok=$false; reason=('combo_operation_failed_' + $_.Exception.GetType().Name)}
            } finally {
                if (-not $readyForClick -and $expanded -and (Test-NovaActiveRoot $root) -and $ep.Current.ExpandCollapseState.ToString() -eq 'Expanded') {
                    $ep.Collapse()
                }
            }
        } else {
            $pattern.SetValue($desired)
        }
    }
    return @{ok=$true; attempted=$true}
}
function Test-NovaCalcZeroDisplay([string]$raw) {
    $t = ($raw -replace '\s+', ' ').Trim()
    if ([string]::IsNullOrWhiteSpace($t)) { return $false }
    if ($t -match '^[0]+(?:[.,]0+)?$') { return $true }
    if ($t -match '(?i)(?:muestra|is|es)\s*[:\-]?\s*0(?:[.,]0+)?\s*$') { return $true }
    return $false
}
function Read-NovaCalcDisplay($root) {
    $resCond = [System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'CalculatorResults'
    )
    $resEl = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $resCond)
    if ($null -ne $resEl) { return [string]$resEl.Current.Name }
    return ''
}
function Invoke-NovaCalcButton($root, [string]$aid, $names) {
    $el = $null
    if (-not [string]::IsNullOrWhiteSpace($aid)) {
        $cId = [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid
        )
        $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cId)
    }
    if ($null -eq $el -and $null -ne $names) {
        foreach ($nm in $names) {
            $sNm = [string]$nm
            if ([string]::IsNullOrWhiteSpace($sNm)) { continue }
            $cNm = [System.Windows.Automation.PropertyCondition]::new(
                [System.Windows.Automation.AutomationElement]::NameProperty, $sNm
            )
            $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cNm)
            if ($null -ne $el) { break }
        }
    }
    if ($null -eq $el) { return @{ found = $false; invoked = $false } }
    $pat = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pat) -and $null -ne $pat) {
        $pat.Invoke()
        return @{ found = $true; invoked = $true }
    }
    return @{ found = $true; invoked = $false }
}
function Get-NovaDesktop($req) {
    $d = $req.desktop
    $act = [string]$d.action
    $hwnd = [IntPtr]::new([int64]$req.hwnd)
    if ($hwnd -eq [IntPtr]::Zero) { return @{ ok = $false; error = 'HWND inválido.' } }
    $root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
    if ($null -eq $root) { return @{ ok = $false; found = $false; invoked = $false; error = 'No se pudo obtener elemento UIA para el HWND.' } }

    if ($act -eq 'input_target') {
        # Read only. Never invoke the control or return edit values.
        $node = if ($null -ne $d.x) {
            [System.Windows.Automation.AutomationElement]::FromPoint([System.Windows.Point]::new($d.x,$d.y))
        } else { [System.Windows.Automation.AutomationElement]::FocusedElement }
        $walker = [System.Windows.Automation.TreeWalker]::RawViewWalker
        $labels = @()
        $role = ''
        for ($i=0; $i -lt 40 -and $null -ne $node; $i++) {
            if ([System.Windows.Automation.Automation]::Compare($node,$root)) {
                return @{ok=$true; labels=$labels; role=$role; title=[string]$root.Current.Name}
            }
            $cur = $node.Current
            if ($cur.IsPassword) { return @{ok=$false} }
            $kind = $cur.ControlType.ProgrammaticName.Split('.')[-1]
            if (-not $role -or $kind -in @('Button','MenuItem','Edit')) { $role = $kind }
            if ($kind -in @('Button','MenuItem','Hyperlink','SplitButton','Window','ListItem','Custom','Image','Text') -and $labels.Count -lt 8) {
                foreach ($s in @($cur.Name,$cur.HelpText,$cur.AutomationId)) {
                    if ($s) { $labels += $s.Substring(0,[Math]::Min(160,$s.Length)) }
                }
            }
            $node = $walker.GetParent($node)
        }
        return @{ok=$false}
    }

    if ($act -eq 'calc_sequence') {
        $clearFirst = if ($null -ne $d.clear_first) { [bool]$d.clear_first } else { $true }
        $invoked = 0
        $preDisp = Read-NovaCalcDisplay $root
        $cleared = $false
        if ($clearFirst) {
            for ($attempt = 0; $attempt -lt 2; $attempt++) {
                $clr = Invoke-NovaCalcButton $root 'clearButton' @('Borrar', 'Clear', 'Limpiar')
                if (-not $clr.invoked) {
                    $clr = Invoke-NovaCalcButton $root 'clearEntryButton' @('Borrar entrada', 'Clear entry')
                }
                if ($clr.invoked) { $invoked++ }
                for ($p = 0; $p -lt 6; $p++) {
                    Start-Sleep -Milliseconds 15
                    $nowDisp = Read-NovaCalcDisplay $root
                    if (Test-NovaCalcZeroDisplay $nowDisp) { $cleared = $true; break }
                }
                if ($cleared) { break }
            }
        }
        $steps = @($d.steps)
        $beforeStepsDisp = Read-NovaCalcDisplay $root
        foreach ($st in $steps) {
            if ($null -eq $st) { continue }
            $stId = [string]$st.id
            if ($clearFirst -and $cleared -and ($stId -eq 'clearButton' -or $stId -eq 'clearEntryButton')) { continue }
            $res = Invoke-NovaCalcButton $root $stId $st.names
            if (-not $res.found) {
                if ([bool]$st.optional) { continue }
                return @{ ok = $false; invoked_count = $invoked; cleared = $cleared; error = ('Botón UIA no encontrado: ' + $stId) }
            }
            if (-not $res.invoked) {
                if ([bool]$st.optional) { continue }
                return @{ ok = $false; invoked_count = $invoked; cleared = $cleared; error = ('Sin InvokePattern en botón: ' + $stId) }
            }
            $invoked++
            Start-Sleep -Milliseconds 12
        }
        $dispRaw = ''
        $prevRaw = $beforeStepsDisp
        $stable = 0
        for ($p = 0; $p -lt 12; $p++) {
            Start-Sleep -Milliseconds 15
            $dispRaw = Read-NovaCalcDisplay $root
            if (-not [string]::IsNullOrWhiteSpace($dispRaw) -and $dispRaw -eq $prevRaw) {
                $stable++
                if ($stable -ge 2 -and ($dispRaw -ne $beforeStepsDisp -or $p -ge 3)) { break }
            } else {
                $stable = 0
            }
            $prevRaw = $dispRaw
        }
        return @{
            ok = $true
            invoked_count = $invoked
            cleared = [bool]$cleared
            pre_display = $preDisp
            display_raw = $dispRaw
            window_title = [string]$root.Current.Name
        }
    }

    if ($act -eq 'read_state') {
        $valPatId = [System.Windows.Automation.ValuePattern]::Pattern
        $txtPatId = [System.Windows.Automation.TextPattern]::Pattern
        $aid = [string]$d.automation_id
        $cname = [string]$d.control_name
        if (-not [string]::IsNullOrWhiteSpace($aid) -or -not [string]::IsNullOrWhiteSpace($cname)) {
            $el = $null
            if (-not [string]::IsNullOrWhiteSpace($aid)) {
                $c1 = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid)
                $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c1)
            }
            if ($null -eq $el -and -not [string]::IsNullOrWhiteSpace($cname)) {
                $c2 = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, $cname)
                $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c2)
            }
            if ($null -eq $el) {
                return @{ ok = $false; found = $false; text = ''; display_raw = ''; window_title = [string]$root.Current.Name; error = 'Control UIA solicitado no encontrado.' }
            }
            if ($el.Current.IsPassword) {
                return @{ ok = $false; found = $false; text = ''; display_raw = ''; window_title = [string]$root.Current.Name; error = 'Control sensible omitido.' }
            }
            $txt = [string]$el.Current.Name
            $vp = $null
            if ($el.TryGetCurrentPattern($valPatId, [ref]$vp) -and $null -ne $vp -and -not [string]::IsNullOrEmpty($vp.Current.Value)) {
                $txt = [string]$vp.Current.Value
            }
            return @{ ok = $true; found = $true; text = $txt; display_raw = $txt; window_title = [string]$root.Current.Name }
        }
        $maxItems = [int](if ($d.max_items) { $d.max_items } else { 20 })
        if ($maxItems -lt 1) { $maxItems = 1 } elseif ($maxItems -gt 40) { $maxItems = 40 }
        $ct = [System.Windows.Automation.ControlType]
        $cond = [System.Windows.Automation.OrCondition]::new(
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Document),
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Edit),
            [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ControlTypeProperty, $ct::Text)
        )
        $items = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
        $parts = New-Object System.Collections.Generic.List[string]
        foreach ($el in $items) {
            if ($parts.Count -ge $maxItems) { break }
            if ($el.Current.IsPassword) { continue }
            $vp = $null; $tp = $null; $s = ''
            if ($el.TryGetCurrentPattern($valPatId, [ref]$vp) -and $null -ne $vp) {
                $s = [string]$vp.Current.Value
            } elseif ($el.TryGetCurrentPattern($txtPatId, [ref]$tp) -and $null -ne $tp) {
                $s = [string]$tp.DocumentRange.GetText(500)
            } else {
                $s = [string]$el.Current.Name
            }
            $s = ($s -replace '\r\n', "`n").Trim()
            if (-not [string]::IsNullOrWhiteSpace($s)) { $parts.Add($s) }
        }
        $joined = ($parts -join "`n")
        if ($joined.Length -gt 2000) { $joined = $joined.Substring(0, 2000) }
        return @{ ok = $true; found = ($parts.Count -gt 0); text = $joined; display_raw = $joined; window_title = [string]$root.Current.Name }
    }

    if ($act -eq 'invoke_control') {
        $aid = [string]$d.automation_id
        $cname = [string]$d.control_name
        $el = $null
        if (-not [string]::IsNullOrWhiteSpace($aid)) {
            $c1 = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid)
            $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c1)
        }
        if ($null -eq $el -and -not [string]::IsNullOrWhiteSpace($cname)) {
            $c2 = [System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::NameProperty, $cname)
            $el = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c2)
        }
        if ($null -eq $el) {
            return @{ ok = $false; invoked = $false; error = 'Control UIA no encontrado en la ventana.' }
        }
        $risk = '(?i)delete|remove|trash|eliminar|borrar|papelera|suprimir|discard|descartar|enviar|send'
        if (($el.Current.Name+' '+$el.Current.HelpText+' '+$el.Current.AutomationId+' '+$root.Current.Name) -match $risk -or
            ($cname -and $el.Current.Name -ne $cname)) {
            return @{ok=$false; invoked=$false; error='Control cambiado o sensible. Revisa la ventana.'}
        }
        $inv = $null; $tog = $null; $sel = $null
        if ($el.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$inv) -and $null -ne $inv) {
            $inv.Invoke()
            return @{ ok = $true; invoked = $true; pattern = 'InvokePattern'; name = [string]$el.Current.Name }
        } elseif ($el.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$tog) -and $null -ne $tog) {
            $tog.Toggle()
            return @{ ok = $true; invoked = $true; pattern = 'TogglePattern'; name = [string]$el.Current.Name }
        } elseif ($el.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$sel) -and $null -ne $sel) {
            $sel.Select()
            return @{ ok = $true; invoked = $true; pattern = 'SelectionItemPattern'; name = [string]$el.Current.Name }
        }
        return @{ ok = $false; invoked = $false; error = 'El control no admite Invoke/Toggle/SelectionPattern.' }
    }

    if ($act -eq 'inspect_tree') {
        $maxControls = [int](if ($d.max_controls) { $d.max_controls } else { 40 })
        if ($maxControls -lt 4) { $maxControls = 4 } elseif ($maxControls -gt 80) { $maxControls = 80 }
        $ct = [System.Windows.Automation.ControlType]
        $ae = [System.Windows.Automation.AutomationElement]
        $interactiveCond = [System.Windows.Automation.OrCondition]::new(
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::Button),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::Edit),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::MenuItem),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::TabItem),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::Hyperlink),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::CheckBox),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::RadioButton),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::ComboBox),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::ListItem),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::TreeItem),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::Slider),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::SplitButton),
            [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::Document),
            [System.Windows.Automation.PropertyCondition]::new($ae::IsPasswordProperty, $true)
        )
        $out = New-Object System.Collections.Generic.List[object]
        $seen = New-Object 'System.Collections.Generic.HashSet[string]'
        function Add-TreeItem($el) {
            if ($out.Count -ge $maxControls) { return }
            $cur = $el.Current
            if ($cur.IsOffscreen) { return }
            $r = $cur.BoundingRectangle
            if ([double]::IsInfinity($r.Left) -or [double]::IsNaN($r.Left) -or [double]::IsInfinity($r.Width) -or [double]::IsNaN($r.Width) -or $r.Width -lt 2 -or $r.Height -lt 2) { return }
            $isPw = [bool]$cur.IsPassword
            $name = ([string]$cur.Name -replace '\s+', ' ').Trim()
            $aid = ([string]$cur.AutomationId).Trim()
            if (-not $isPw -and [string]::IsNullOrWhiteSpace($name) -and [string]::IsNullOrWhiteSpace($aid)) { return }
            $rid = ($el.GetRuntimeId() -join ':')
            if (-not [string]::IsNullOrEmpty($rid) -and -not $seen.Add($rid)) { return }
            if ($name.Length -gt 120) { $name = $name.Substring(0, 120) }
            if ($aid.Length -gt 80) { $aid = $aid.Substring(0, 80) }
            $out.Add(@{
                name = $name
                automation_id = $aid
                control_type = [string]$cur.ControlType.ProgrammaticName
                is_password = $isPw
                rect = @{
                    x = [int][Math]::Round($r.Left)
                    y = [int][Math]::Round($r.Top)
                    w = [int][Math]::Round($r.Width)
                    h = [int][Math]::Round($r.Height)
                }
            })
        }
        $primary = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $interactiveCond)
        foreach ($el in $primary) {
            if ($out.Count -ge $maxControls) { break }
            Add-TreeItem $el
        }
        if ($out.Count -lt $maxControls) {
            $textCond = [System.Windows.Automation.PropertyCondition]::new($ae::ControlTypeProperty, $ct::Text)
            $texts = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $textCond)
            foreach ($el in $texts) {
                if ($out.Count -ge $maxControls) { break }
                Add-TreeItem $el
            }
        }
        return @{
            ok = $true
            found = ($out.Count -gt 0 -or -not [string]::IsNullOrWhiteSpace([string]$root.Current.Name))
            window_title = [string]$root.Current.Name
            controls = $out.ToArray()
        }
    }

    return @{ ok = $false; error = 'Acción desktop UIA no soportada.' }
}
[Console]::WriteLine('{"ready":true}')
while ($null -ne ($line = [Console]::ReadLine())) {
    try {
        $req = $line | ConvertFrom-Json
        $items = if ($null -ne $req.edit) { @(Get-NovaEdit $req) } elseif ($null -ne $req.control) { @(Get-NovaControl $req) } elseif ($null -ne $req.desktop) { @(Get-NovaDesktop $req) } else { @(Get-NovaSnapshot $req) }
        $json = ConvertTo-Json -InputObject @{ id = $req.id; items = @($items) } -Depth 6 -Compress
        [Console]::WriteLine($json)
    } catch {
        [Console]::WriteLine((ConvertTo-Json -InputObject @{ id = $req.id; items = @(); error = 'uia_query_failed' } -Compress))
    }
}
