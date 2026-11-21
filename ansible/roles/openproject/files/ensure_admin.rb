# Make OpenProject's administrator match the credentials the deployer holds
# (the stack's secret store). Run by the seeder on every deploy, so a changed
# password applies at the next deploy.
#
# - The login gets an active admin account with exactly that password and no
#   forced reset. Created if missing.
# - If the login is not "admin", the seeded default "admin" account is locked,
#   so admin/admin can never be used.
# - With no credentials provided, nothing changes (OpenProject's seed defaults).
# Prints the login only, never the password.
def pac_ensure_admin
login = ENV.fetch("PAC_ADMIN_LOGIN", "").strip
password = File.exist?("/run/secrets/openproject_admin_password") ? File.read("/run/secrets/openproject_admin_password").strip : ""
if login.empty? || password.empty?
  puts "pac: no OpenProject admin credentials provided; leaving accounts unchanged"
  return
end

user = User.find_by(login: login) || User.new(
  login: login,
  firstname: "PAC",
  lastname: "Administrator",
  mail: ENV.fetch("PAC_ADMIN_EMAIL", "#{login.gsub(/[^A-Za-z0-9._-]/, '-')}@example.invalid"),
  language: "en"
)
user.admin = true
user.status = :active
user.password = password
user.password_confirmation = password
user.force_password_change = false
unless user.save
  # Never block OpenProject's start over credentials: report and leave as is.
  puts "pac: OpenProject refused the admin credentials: #{user.errors.full_messages.join('; ')}"
  return
end

if login != "admin"
  default = User.find_by(login: "admin")
  if default && !default.locked?
    default.lock!
    puts "pac: locked the seeded default admin account"
  end
end
puts "pac: OpenProject admin #{login} is active"
puts "pac: owner-id #{user.id}"
end

pac_ensure_admin
