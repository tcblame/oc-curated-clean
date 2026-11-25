$ErrorActionPreference='Stop'
[Console]::InputEncoding=[Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Net.Http
$p=([Console]::In.ReadToEnd()|ConvertFrom-Json)
$u=[Uri]$p.url
if($u.Scheme -cne 'https' -or $u.Host -cne 'api.github.com' -or !$u.AbsolutePath.StartsWith('/repos/tcblame/oc-curated/')){throw '请求目标不在授权仓库范围'}
if($p.method -notin @('GET','POST','PATCH')){throw 'HTTP方法不在交接范围'}
$handler=[Net.Http.HttpClientHandler]::new();$handler.AllowAutoRedirect=$false
$client=[Net.Http.HttpClient]::new($handler);$client.Timeout=[TimeSpan]::FromSeconds(25)
try {
 $request=[Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($p.method),$p.url)
 $request.Headers.Authorization=[Net.Http.Headers.AuthenticationHeaderValue]::new('Bearer',$p.token)
 $request.Headers.Add('Accept','application/vnd.github+json')
 $request.Headers.Add('User-Agent','new-oc-text-handoff')
 $request.Headers.Add('X-GitHub-Api-Version','2022-11-28')
 if($null -ne $p.body){$body=$p.body|ConvertTo-Json -Depth 100 -Compress;$request.Content=[Net.Http.StringContent]::new($body,[Text.Encoding]::UTF8,'application/json')}
 $response=$client.SendAsync($request).GetAwaiter().GetResult()
 $text=$response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
 @{status=[int]$response.StatusCode;body=$text}|ConvertTo-Json -Depth 5 -Compress
} catch { @{status=0;error_type=$_.Exception.GetType().Name}|ConvertTo-Json -Compress }
finally{$client.Dispose();$handler.Dispose()}
